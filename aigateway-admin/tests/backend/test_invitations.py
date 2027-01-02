"""WP05：统一邀请生命周期、授权范围、双库接受与组织/团队邀请接口测试。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi import FastAPI

import server.main as admin_main
from server.auth.store import AuthError, AuthStore, hash_password, utc_iso
from server.core.read_helpers import _optional_columns
from server.onboarding import invitation_routes, invitations, mail
from server.onboarding.store import OnboardingStore
from server.system import change_flow

SECRET_ENV = "ADMIN_MAIL_SECRET_KEY"
TEST_SECRET_KEY = "test-mail-secret-key-0123456789abcdef"  # test-only
TEST_PASSWORD = "StrongPassw0rd!2026"

KEYS_SCHEMA = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, enabled INTEGER NOT NULL, name TEXT
);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, login_name TEXT,
    display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT,
    created_at TEXT, updated_at TEXT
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
CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0);
CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0);
"""


def _make_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(KEYS_SCHEMA)
        conn.executescript(
            """
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'组织 A');
            INSERT INTO organizations VALUES ('org-b','t1','internal',1,'组织 B');
            INSERT INTO organizations VALUES ('org-off','t1','internal',0,'停用组织');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-off','t1','org-a','停用团队',NULL,NULL,0,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-standalone','t1',NULL,'独立团队',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-standalone2','t1',NULL,'独立团队 2',NULL,NULL,1,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1,NULL);
            """
        )
        conn.commit()
    finally:
        conn.close()


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def now(self) -> int:
        return int(self.t)

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeRunner:
    """测试用 admin apply：把规范化后的 ops 幂等写入临时身份库。"""

    def __init__(self, keys_db: str, *, fail: bool = False, fail_after_write: bool = False):
        self.keys_db = keys_db
        self.fail = fail
        self.fail_after_write = fail_after_write
        self.calls: list[dict] = []

    async def __call__(self, doc: dict, plan_only: bool):
        self.calls.append(doc)
        if self.fail:
            raise RuntimeError("SQL secret=should-never-leak")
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
            conn.commit()
        finally:
            conn.close()
        if self.fail_after_write:
            raise RuntimeError("SQL secret=should-never-leak")
        return 0, {
            "ok": True,
            "change_id": doc["change_id"],
            "replayed": len(self.calls) > 1,
            "changes": [{"op": op["op"]} for op in doc["ops"]],
            "reload_required": False,
        }, "", None


class BlockingChangeFlow:
    def __init__(self, started: asyncio.Event, release: asyncio.Event):
        self.started = started
        self.release = release
        self.calls: list[list[dict]] = []

    async def apply_onboarding_identity_ops(self, ops, **kwargs):
        self.calls.append(ops)
        self.started.set()
        await self.release.wait()
        return {
            "ok": True, "status": "applied", "error": None, "retryable": False,
            "change_id": "onb_test", "ops_count": len(ops),
        }


class InvitationFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin_db = str(root / "admin.db")
        self.keys_db = str(root / "keys.db")
        self.clock = FakeClock()
        AuthStore(self.admin_db, now_fn=self.clock).initialize()
        self.store = OnboardingStore(self.admin_db, now_fn=self.clock)
        _make_keys_db(Path(self.keys_db))
        self.roles: dict[str, str] = {}
        self.main = SimpleNamespace(
            ADMIN_DB=self.admin_db,
            KEYS_DB=self.keys_db,
            REGISTRY_DB=str(root / "registry.db"),
            _optional_columns=_optional_columns,
            _role_of=lambda account_id: self.roles.get(account_id),
        )
        self.env_patch = mock.patch.dict(os.environ, {SECRET_ENV: TEST_SECRET_KEY}, clear=False)
        self.env_patch.start()
        mail.clear_payloads()
        self.cf_patch = mock.patch.object(change_flow, "_main", return_value=self.main)
        self.cf_patch.start()
        self.runner = FakeRunner(self.keys_db)
        self._seed_accounts()

    def tearDown(self):
        self.cf_patch.stop()
        self.env_patch.stop()
        mail.clear_payloads()
        self.tmp.cleanup()

    # ── 夹具 ──
    def raw_rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def raw_row(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.raw_rows(sql, params)
        return rows[0] if rows else None

    def raw_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def keys_rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.keys_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def keys_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys_db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _create_account(
        self, login_name: str, *, role: str | None = None, email: str | None = None,
        status: str = "active", password: str | None = TEST_PASSWORD,
        display_name: str | None = None, kind: str = "internal",
    ) -> str:
        account_id = "u-" + secrets.token_hex(5)
        now_iso = utc_iso(self.clock.now())
        hash_value = hash_password(password) if password else None
        self.raw_exec(
            "INSERT INTO admin_accounts(id, kind, login_name, display_name, password_hash, status, "
            "must_change_password, created_by, created_at, email, email_verified_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
            (
                account_id, kind, login_name, display_name or login_name, hash_value, status,
                0, "test", now_iso, email,
            ),
        )
        if role is not None:
            self.roles[account_id] = role
            self.raw_exec(
                "INSERT INTO admin_account_roles(account_id, role, updated_by, updated_at) "
                "VALUES(?,?,?,?)",
                (account_id, role, "test", now_iso),
            )
        return account_id

    def add_org_member(self, account_id: str, org_id: str, role: str = "org_member", enabled: int = 1) -> None:
        self.keys_exec(
            "INSERT INTO organization_memberships(user_id, organization_id, user_role, enabled) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
            "user_role=excluded.user_role, enabled=excluded.enabled",
            (account_id, org_id, role, enabled),
        )

    def add_team_member(self, team_id: str, account_id: str, role: str = "user", enabled: int = 1) -> None:
        self.keys_exec(
            "INSERT INTO team_memberships(team_id, user_id, role, enabled) VALUES(?,?,?,?) "
            "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
            (team_id, account_id, role, enabled),
        )

    def _seed_accounts(self) -> None:
        self.platform_admin = self._create_account("root", role="platform_admin", email="root@example.com")
        self.ops_account = self._create_account("ops", role="ops", email="ops@example.com")
        self.machine_account = self._create_account("machine", role="machine", email="machine@example.com")
        self.org_admin_a = self._create_account("orgadmin", role="org_admin", email="orgadmin@example.com")
        self.add_org_member(self.org_admin_a, "org-a", "org_admin")
        self.org_admin_b = self._create_account("orgadminb", role="org_admin", email="orgadminb@example.com")
        self.add_org_member(self.org_admin_b, "org-b", "org_admin")
        self.org_admin_multi = self._create_account("orgadminm", role="org_admin", email="orgadminm@example.com")
        self.add_org_member(self.org_admin_multi, "org-a", "org_admin")
        self.add_org_member(self.org_admin_multi, "org-b", "org_admin")
        self.org_member_a = self._create_account("member", role="org_member", email="orgmember@example.com")
        self.add_org_member(self.org_member_a, "org-a", "org_member")
        self.team_admin_a = self._create_account("teamadmin", role="org_member", email="teamadmin@example.com")
        self.add_org_member(self.team_admin_a, "org-a", "org_member")
        self.add_team_member("tm-a", self.team_admin_a, "admin")
        self.add_team_member("tm-a2", self.team_admin_a, "admin")
        self.team_admin_im = self._create_account("teamadminim", role="internal_member", email="teamadminim@example.com")
        self.add_org_member(self.team_admin_im, "org-a", "org_member")
        self.add_team_member("tm-a", self.team_admin_im, "admin")
        self.team_admin_standalone = self._create_account(
            "standaloneadmin", role="internal_member", email="standaloneadmin@example.com"
        )
        self.add_team_member("tm-standalone", self.team_admin_standalone, "admin")
        self.team_admin_b = self._create_account("teamadminb", role="org_member", email="teamadminb@example.com")
        self.add_org_member(self.team_admin_b, "org-b", "org_member")
        self.add_team_member("tm-b", self.team_admin_b, "admin")
        self.org_member_not_admin = self._create_account(
            "plainmember", role="org_member", email="plainmember@example.com"
        )
        self.add_org_member(self.org_member_not_admin, "org-a", "org_member")
        self.add_team_member("tm-a", self.org_member_not_admin, "user")
        # 已存在账号：已有组织成员（团队管理员可邀请）
        self.existing_org_member = self._create_account(
            "member-existing", role="org_member", email="member@example.com"
        )
        self.add_org_member(self.existing_org_member, "org-a", "org_member")
        # 已存在账号但无组织成员关系
        self.existing_no_org = self._create_account(
            "noorg-existing", role="org_member", email="noorg@example.com"
        )
        # 已停用账号
        self.existing_disabled = self._create_account(
            "disabled-existing", role=None, email="disabled@example.com", status="disabled"
        )

    def ctx(self, account_id: str) -> dict:
        return {"account_id": account_id, "session_id": "sess-" + account_id, "login_name": account_id}

    def configure_mail(self, *, enabled: bool = True) -> None:
        self.store.save_mail_settings(
            {
                "enabled": enabled,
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
            },
            actor="test",
        )

    def latest_delivery(self, invitation_id: str) -> sqlite3.Row | None:
        return self.raw_row(
            "SELECT * FROM admin_mail_deliveries WHERE related_kind='invitation' "
            "AND related_id=? ORDER BY rowid DESC LIMIT 1",
            (invitation_id,),
        )

    def token_from_mail(self, invitation_id: str) -> str:
        row = self.latest_delivery(invitation_id)
        assert row is not None, "应存在邀请邮件投递"
        payload = mail.get_pending_payload(row["id"])
        assert payload is not None, "应存在待发送邮件内容"
        match = re.search(r"/accept-invite#token=([^\s\"'<]+)", payload.text_body)
        assert match is not None, "邮件正文应包含邀请链接"
        return urllib.parse.unquote(match.group(1))

    def create_org_invite(
        self, org_id: str = "org-a", email: str = "new@example.com", *,
        actor: str | None = None, role: str = "org_member", initial_team_ids=None,
    ) -> dict:
        return invitations.create_invitation(
            self.store, self.main, self.ctx(actor or self.platform_admin),
            target_type="organization", email=email, organization_id=org_id,
            role=role, initial_team_ids=initial_team_ids,
        )

    def create_team_invite(
        self, team_id: str = "tm-a", email: str = "new@example.com", *,
        actor: str | None = None, role: str = "user",
    ) -> dict:
        return invitations.create_invitation(
            self.store, self.main, self.ctx(actor or self.platform_admin),
            target_type="team", email=email, team_id=team_id, role=role,
        )

    def accept(
        self, token: str, password: str | None = None, display_name: str | None = None, *,
        runner=None, change_flow_module=None,
    ) -> dict:
        return asyncio.run(
            invitations.accept_invitation(
                self.store, self.main, token, password, display_name,
                change_flow_module=change_flow_module,
                runner=runner if runner is not None else self.runner,
            )
        )

    def retry(
        self, invitation_id: str | None = None, *, job_id: str | None = None,
        ctx: dict | None = None, runner=None, change_flow_module=None,
    ) -> dict:
        return asyncio.run(
            invitations.retry_invitation_job(
                self.store, self.main, invitation_id, job_id=job_id, ctx=ctx,
                change_flow_module=change_flow_module,
                runner=runner if runner is not None else self.runner,
            )
        )

    def assert_error(self, code: str, *, status: int | None = None):
        return _ErrorContext(self, code, status)


class _ErrorContext:
    def __init__(self, case: unittest.TestCase, code: str, status: int | None):
        self.case = case
        self.code = code
        self.status = status
        self.exc = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.case.fail(f"期望抛出 InvitationError({self.code})")
        if not issubclass(exc_type, invitations.InvitationError):
            return False
        self.exc = exc
        self.case.assertEqual(exc.code, self.code)
        if self.status is not None:
            self.case.assertEqual(exc.status, self.status)
        return True


# ── T025：创建、重发、撤销、列表与状态推导 ─────────────────────────


class InvitationLifecycleTests(InvitationFixture):
    def test_create_org_invitation_normalizes_email_and_hashes_token(self):
        self.configure_mail()
        result = self.create_org_invite(
            org_id="org-a", email="  Bob@Example.COM ", role="org_member",
            initial_team_ids=["tm-a"],
        )
        invitation = result["invitation"]
        token = result["invite"]["token"]
        self.assertTrue(token)
        self.assertEqual(result["invite"]["link"], "/accept-invite#token=" + urllib.parse.quote(token, safe=""))
        self.assertEqual(invitation["email"], "bob@example.com")
        self.assertEqual(invitation["target_type"], "organization")
        self.assertEqual(invitation["organization_id"], "org-a")
        self.assertEqual(invitation["initial_team_ids"], ["tm-a"])
        self.assertEqual(invitation["status"], "pending")
        self.assertNotIn("token_hash", invitation)
        self.assertNotIn(token, json.dumps(invitation))
        row = self.raw_row("SELECT * FROM admin_invitations WHERE id=?", (invitation["id"],))
        self.assertEqual(row["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotEqual(row["token_hash"], token)
        self.assertEqual(result["delivery"]["status"], "pending")
        delivery_row = self.latest_delivery(invitation["id"])
        self.assertEqual(delivery_row["recipient_email"], "bob@example.com")
        self.assertIsNone(delivery_row["last_error"])
        self.assertEqual(self.token_from_mail(invitation["id"]), token)

    def test_create_invitation_without_mail_returns_link_and_null_delivery(self):
        result = self.create_org_invite(email="nomail@example.com")
        self.assertIsNone(result["delivery"])
        self.assertTrue(result["invite"]["token"])
        self.assertTrue(result["invite"]["link"].startswith("/accept-invite#token="))
        self.assertEqual(result["invitation"]["status"], "pending")

    def test_mail_failure_keeps_invitation_valid(self):
        self.configure_mail()
        with mock.patch.object(mail, "enqueue_system_mail", side_effect=RuntimeError("smtp secret")):
            result = self.create_org_invite(email="failmail@example.com")
        self.assertIsNone(result["delivery"])
        self.assertEqual(result["invitation"]["status"], "pending")
        self.assertIsNotNone(self.store.get_invitation(result["invitation"]["id"]))

    def test_list_invitations_returns_delivery_summary_without_tokens(self):
        self.configure_mail()
        created = self.create_org_invite(email="list@example.com", initial_team_ids=["tm-a"])
        listed = invitations.list_invitations(
            self.store, self.main, self.ctx(self.org_admin_a),
            target_type="organization", organization_id="org-a",
        )
        self.assertEqual(len(listed), 1)
        item = listed[0]
        self.assertEqual(item["id"], created["invitation"]["id"])
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["role"], "org_member")
        self.assertEqual(item["initial_team_ids"], ["tm-a"])
        self.assertEqual(item["delivery"]["status"], "pending")
        self.assertNotIn("token", item)
        self.assertNotIn("token_hash", item)
        self.assertNotIn(created["invite"]["token"], json.dumps(listed))

    def test_status_derivation_expired_and_revoked(self):
        created = self.create_org_invite(email="expire@example.com")
        inv_id = created["invitation"]["id"]
        self.clock.advance(8 * 24 * 3600)
        listed = invitations.list_invitations(
            self.store, self.main, self.ctx(self.platform_admin),
            target_type="organization", organization_id="org-a",
        )
        self.assertEqual(listed[0]["status"], "expired")
        with self.assert_error("invite_expired", status=400):
            self.accept(created["invite"]["token"], TEST_PASSWORD, "Expire")

    def test_revoke_pending_and_repeat_is_idempotent(self):
        created = self.create_org_invite(email="revoke@example.com")
        inv_id = created["invitation"]["id"]
        first = invitations.revoke_invitation(
            self.store, self.main, self.ctx(self.platform_admin), inv_id,
            target_type="organization", organization_id="org-a",
        )
        self.assertEqual(first["invitation"]["status"], "revoked")
        second = invitations.revoke_invitation(
            self.store, self.main, self.ctx(self.platform_admin), inv_id,
            target_type="organization", organization_id="org-a",
        )
        self.assertEqual(second["invitation"]["status"], "revoked")
        info = invitations.get_invite_info_for_accept(self.store, self.main, created["invite"]["token"])
        self.assertEqual(info, {"valid": False, "reason": "invalid"})
        with self.assert_error("invite_invalid", status=400):
            self.accept(created["invite"]["token"], TEST_PASSWORD, "Revoked")

    def test_resend_revokes_old_token_and_keeps_history(self):
        self.configure_mail()
        created = self.create_org_invite(email="resend@example.com", initial_team_ids=["tm-a"])
        old_id = created["invitation"]["id"]
        old_token = created["invite"]["token"]
        resent = invitations.resend_invitation(
            self.store, self.main, self.ctx(self.platform_admin), old_id,
            target_type="organization", organization_id="org-a",
        )
        new_id = resent["invitation"]["id"]
        new_token = resent["invite"]["token"]
        self.assertNotEqual(old_id, new_id)
        self.assertNotEqual(old_token, new_token)
        old_record = self.store.get_invitation(old_id)
        self.assertIsNotNone(old_record["revoked_at"])
        self.assertEqual(old_record["status"], "revoked")
        old_info = invitations.get_invite_info_for_accept(self.store, self.main, old_token)
        self.assertEqual(old_info, {"valid": False, "reason": "invalid"})
        new_info = invitations.get_invite_info_for_accept(self.store, self.main, new_token)
        self.assertTrue(new_info["valid"])
        listed = invitations.list_invitations(
            self.store, self.main, self.ctx(self.platform_admin),
            target_type="organization", organization_id="org-a",
        )
        self.assertEqual({item["id"] for item in listed}, {old_id, new_id})
        self.assertEqual(len(self.raw_rows("SELECT id FROM admin_mail_deliveries WHERE related_kind='invitation'")), 2)

    def test_resend_does_not_revoke_old_before_new_invitation_created(self):
        created = self.create_org_invite(email="atomic-resend@example.com")
        token = created["invite"]["token"]
        with mock.patch.object(self.store, "create_invitation", side_effect=RuntimeError("db down")):
            with self.assert_error("invitation_unavailable", status=503):
                invitations.resend_invitation(
                    self.store, self.main, self.ctx(self.platform_admin),
                    created["invitation"]["id"],
                    target_type="organization", organization_id="org-a",
                )
        old = self.store.get_invitation(created["invitation"]["id"])
        self.assertIsNone(old["revoked_at"])
        self.assertTrue(
            invitations.get_invite_info_for_accept(self.store, self.main, token)["valid"]
        )

    def test_resend_and_revoke_consumed_invitation_conflict(self):
        created = self.create_org_invite(email="consumed@example.com")
        token = created["invite"]["token"]
        self.accept(token, TEST_PASSWORD, "Consumed")
        inv_id = created["invitation"]["id"]
        for action in ("resend", "revoke"):
            with self.subTest(action=action):
                if action == "resend":
                    call = lambda: invitations.resend_invitation(
                        self.store, self.main, self.ctx(self.platform_admin), inv_id,
                        target_type="organization", organization_id="org-a",
                    )
                else:
                    call = lambda: invitations.revoke_invitation(
                        self.store, self.main, self.ctx(self.platform_admin), inv_id,
                        target_type="organization", organization_id="org-a",
                    )
                with self.assert_error("invite_state_conflict", status=409):
                    call()

    def test_same_email_multiple_targets_create_separate_pending_invitations(self):
        org_a = self.create_org_invite(org_id="org-a", email="multi@example.com")
        org_b = self.create_org_invite(org_id="org-b", email="multi@example.com")
        team = self.create_team_invite(team_id="tm-a", email="multi@example.com")
        ids = {org_a["invitation"]["id"], org_b["invitation"]["id"], team["invitation"]["id"]}
        self.assertEqual(len(ids), 3)
        for item in (org_a, org_b, team):
            self.assertEqual(item["invitation"]["status"], "pending")

    def test_invalid_email_rejected(self):
        with self.assert_error("invalid_email", status=422):
            self.create_org_invite(email="not-an-email")

    def test_disabled_org_rejected_for_platform_admin(self):
        with self.assert_error("out_of_scope", status=403):
            self.create_org_invite(org_id="org-off", email="x@example.com")


# ── T026：组织邀请授权、角色与初始团队 ─────────────────────────────


class OrgInvitationAuthorizationTests(InvitationFixture):
    def test_platform_admin_allows_any_enabled_org_and_any_email(self):
        for org_id in ("org-a", "org-b"):
            with self.subTest(org_id=org_id):
                result = self.create_org_invite(org_id=org_id, email="anyone@gmail.example")
                self.assertEqual(result["invitation"]["organization_id"], org_id)
                self.assertEqual(result["invitation"]["role"], "org_member")
        with self.assert_error("out_of_scope", status=403):
            self.create_org_invite(org_id="org-off", email="x@example.com")
        with self.assert_error("out_of_scope", status=403):
            self.create_org_invite(org_id="org-missing", email="x@example.com")

    def test_org_admin_own_org_allowed_cross_org_out_of_scope_without_leak(self):
        result = self.create_org_invite(org_id="org-a", email="ok@example.com", actor=self.org_admin_a)
        self.assertEqual(result["invitation"]["organization_id"], "org-a")
        messages = []
        for org_id in ("org-b", "org-missing"):
            with self.subTest(org_id=org_id):
                with self.assert_error("out_of_scope", status=403) as err:
                    self.create_org_invite(org_id=org_id, email="x@example.com", actor=self.org_admin_a)
                messages.append((err.exc.status, err.exc.code, err.exc.message))
        self.assertEqual(messages[0], messages[1])

    def test_org_admin_multi_org_membership_allows_both(self):
        for org_id in ("org-a", "org-b"):
            with self.subTest(org_id=org_id):
                result = self.create_org_invite(
                    org_id=org_id, email="multi@example.com", actor=self.org_admin_multi
                )
                self.assertEqual(result["invitation"]["organization_id"], org_id)

    def test_non_inviting_roles_are_rejected(self):
        for actor in (
            self.ops_account, self.machine_account, self.org_member_a,
            self.team_admin_a, self.existing_org_member,
        ):
            with self.subTest(actor=actor):
                with self.assert_error("out_of_scope", status=403):
                    self.create_org_invite(email="x@example.com", actor=actor)
        with self.assert_error("out_of_scope", status=403):
            invitations.authorize_org_invitation(None, None, "org-a", [])

    def test_org_admin_role_validation(self):
        for role in ("org_admin", "org_member"):
            with self.subTest(role=role):
                result = self.create_org_invite(email=f"{role}@example.com", role=role)
                self.assertEqual(result["invitation"]["role"], role)
        for role in ("platform_admin", "ops", "user", "", "bogus"):
            with self.subTest(role=role):
                with self.assert_error("invalid_role", status=422):
                    self.create_org_invite(email="badrole@example.com", role=role)
        default = invitations.create_invitation(
            self.store, self.main, self.ctx(self.platform_admin),
            target_type="organization", email="defaultrole@example.com", organization_id="org-a",
        )
        self.assertEqual(default["invitation"]["role"], "org_member")

    def test_initial_teams_must_belong_to_org_and_be_enabled(self):
        ok = self.create_org_invite(
            org_id="org-a", email="teams@example.com", initial_team_ids=["tm-a", "tm-a2"]
        )
        self.assertEqual(ok["invitation"]["initial_team_ids"], ["tm-a", "tm-a2"])
        empty = self.create_org_invite(org_id="org-a", email="empty@example.com", initial_team_ids=[])
        self.assertEqual(empty["invitation"]["initial_team_ids"], [])
        default = self.create_org_invite(org_id="org-a", email="none@example.com")
        self.assertEqual(default["invitation"]["initial_team_ids"], [])
        bad_cases = [
            ["tm-b"],           # 其他组织
            ["tm-off"],         # 停用团队
            ["tm-missing"],     # 不存在
            ["tm-a", "tm-a"],   # 重复
            ["tm-standalone"],  # 独立团队
            ["tm-a", ""],       # 空 id
            "tm-a",             # 类型非法
            [123],              # 类型非法
        ]
        for teams in bad_cases:
            with self.subTest(teams=teams):
                with self.assert_error("invalid_initial_teams", status=422):
                    self.create_org_invite(org_id="org-a", email="badteams@example.com", initial_team_ids=teams)

    def test_authorize_org_invitation_returns_org_and_teams(self):
        auth = invitations.authorize_org_invitation(
            self.main, self.ctx(self.org_admin_a), "org-a", ["tm-a"]
        )
        self.assertEqual(auth["actor_role"], "org_admin")
        self.assertEqual(auth["organization"]["id"], "org-a")
        self.assertEqual(auth["organization"]["name"], "组织 A")
        self.assertEqual(auth["initial_team_ids"], ["tm-a"])
        self.assertEqual(auth["teams"][0]["id"], "tm-a")

    def test_identity_db_unreadable_fails_closed(self):
        self.main.KEYS_DB = str(Path(self.tmp.name) / "missing-keys.db")
        with self.assert_error("invitation_unavailable", status=503):
            self.create_org_invite(email="x@example.com")


# ── T027：团队邀请授权、团队管理员与独立团队 ───────────────────────


class TeamInvitationAuthorizationTests(InvitationFixture):
    def test_platform_admin_allows_any_enabled_team_and_any_email(self):
        org_team = self.create_team_invite(team_id="tm-a", email="brandnew@example.com", role="admin")
        self.assertEqual(org_team["invitation"]["team_id"], "tm-a")
        self.assertEqual(org_team["invitation"]["organization_id"], "org-a")
        self.assertEqual(org_team["invitation"]["role"], "admin")
        standalone = self.create_team_invite(team_id="tm-standalone", email="solo@example.com")
        self.assertEqual(standalone["invitation"]["team_id"], "tm-standalone")
        self.assertIsNone(standalone["invitation"]["organization_id"])
        self.assertEqual(standalone["invitation"]["role"], "user")
        with self.assert_error("out_of_scope", status=403):
            self.create_team_invite(team_id="tm-off", email="x@example.com")
        with self.assert_error("out_of_scope", status=403):
            self.create_team_invite(team_id="tm-missing", email="x@example.com")

    def test_org_admin_own_org_team_allowed_other_org_and_standalone_denied(self):
        own = self.create_team_invite(team_id="tm-a", email="neworgmember@example.com", actor=self.org_admin_a)
        self.assertEqual(own["invitation"]["organization_id"], "org-a")
        for team_id in ("tm-b", "tm-missing", "tm-standalone"):
            with self.subTest(team_id=team_id):
                with self.assert_error("out_of_scope", status=403):
                    self.create_team_invite(team_id=team_id, email="x@example.com", actor=self.org_admin_a)
        with self.assert_error("out_of_scope", status=403):
            self.create_team_invite(team_id="tm-off", email="x@example.com", actor=self.org_admin_a)

    def test_team_admin_can_invite_existing_org_member(self):
        result = self.create_team_invite(
            team_id="tm-a", email="Member@Example.COM", actor=self.team_admin_a
        )
        self.assertEqual(result["invitation"]["email"], "member@example.com")
        self.assertEqual(result["invitation"]["role"], "user")
        # internal_member 作为团队管理员同样受团队范围约束
        result_im = self.create_team_invite(
            team_id="tm-a", email="member@example.com", actor=self.team_admin_im
        )
        self.assertEqual(result_im["invitation"]["email"], "member@example.com")

    def test_team_admin_cannot_create_new_org_member_or_invite_non_member(self):
        for email in ("brandnew@example.com", "noorg@example.com", "disabled@example.com"):
            with self.subTest(email=email):
                with self.assert_error("out_of_scope", status=403):
                    self.create_team_invite(team_id="tm-a", email=email, actor=self.team_admin_a)

    def test_team_admin_scope_is_limited_to_admin_teams(self):
        # 同一团队管理员管理 tm-a 与 tm-a2
        for team_id in ("tm-a", "tm-a2"):
            with self.subTest(team_id=team_id):
                result = self.create_team_invite(
                    team_id=team_id, email="member@example.com", actor=self.team_admin_a
                )
                self.assertEqual(result["invitation"]["team_id"], team_id)
        with self.assert_error("out_of_scope", status=403):
            self.create_team_invite(team_id="tm-b", email="member@example.com", actor=self.team_admin_a)

    def test_non_admin_team_member_and_other_roles_rejected(self):
        for actor in (
            self.org_member_not_admin, self.org_member_a, self.ops_account,
            self.machine_account, self.org_admin_b,
        ):
            with self.subTest(actor=actor):
                with self.assert_error("out_of_scope", status=403):
                    self.create_team_invite(team_id="tm-a", email="member@example.com", actor=actor)

    def test_standalone_team_rules(self):
        # 平台超管可邀请任意邮箱
        solo_new = self.create_team_invite(team_id="tm-standalone", email="solo-new@example.com")
        self.assertEqual(solo_new["invitation"]["team_id"], "tm-standalone")
        # 团队管理员只能邀请已有账号
        existing = self.create_team_invite(
            team_id="tm-standalone", email="member@example.com", actor=self.team_admin_standalone
        )
        self.assertEqual(existing["invitation"]["email"], "member@example.com")
        for email in ("solo-new@example.com", "disabled@example.com", "noorg@example.com"):
            # noorg@example.com 是已有账号，独立团队只看已有账号
            if email == "noorg@example.com":
                allowed = self.create_team_invite(
                    team_id="tm-standalone", email=email, actor=self.team_admin_standalone
                )
                self.assertEqual(allowed["invitation"]["email"], email)
                continue
            with self.subTest(email=email):
                with self.assert_error("out_of_scope", status=403):
                    self.create_team_invite(team_id="tm-standalone", email=email, actor=self.team_admin_standalone)
        with self.assert_error("out_of_scope", status=403):
            self.create_team_invite(
                team_id="tm-standalone2", email="member@example.com", actor=self.team_admin_standalone
            )

    def test_team_role_validation(self):
        for role in ("user", "admin"):
            with self.subTest(role=role):
                result = self.create_team_invite(
                    team_id="tm-a", email=f"role-{role}@example.com", role=role
                )
                self.assertEqual(result["invitation"]["role"], role)
        default = invitations.create_invitation(
            self.store, self.main, self.ctx(self.platform_admin),
            target_type="team", email="default@example.com", team_id="tm-a",
        )
        self.assertEqual(default["invitation"]["role"], "user")
        for role in ("org_admin", "org_member", "owner", "", 123):
            with self.subTest(role=role):
                with self.assert_error("invalid_role", status=422):
                    self.create_team_invite(team_id="tm-a", email="badrole@example.com", role=role)

    def test_team_admin_cross_scope_responses_do_not_distinguish_targets(self):
        responses = []
        for team_id in ("tm-b", "tm-missing"):
            with self.subTest(team_id=team_id):
                with self.assert_error("out_of_scope", status=403) as err:
                    self.create_team_invite(team_id=team_id, email="member@example.com", actor=self.team_admin_a)
                responses.append((err.exc.status, err.exc.code, err.exc.message))
        self.assertEqual(responses[0], responses[1])

    def test_identity_db_unreadable_fails_closed(self):
        self.main.KEYS_DB = str(Path(self.tmp.name) / "missing-keys.db")
        with self.assert_error("invitation_unavailable", status=503):
            self.create_team_invite(team_id="tm-a", email="member@example.com")


# ── T028：邀请接受、已有/新账号与并发消费 ──────────────────────────


class InviteAcceptTests(InvitationFixture):
    def test_get_info_for_new_org_invite(self):
        created = self.create_org_invite(
            org_id="org-a", email="NewUser@Example.COM", role="org_admin",
            initial_team_ids=["tm-a"],
        )
        info = invitations.get_invite_info_for_accept(
            self.store, self.main, created["invite"]["token"]
        )
        self.assertEqual(
            info,
            {
                "valid": True,
                "reason": "ok",
                "target_type": "organization",
                "email": "newuser@example.com",
                "account_id": None,
                "organization_id": "org-a",
                "organization_name": "组织 A",
                "team_id": None,
                "team_name": None,
                "role": "org_admin",
                "role_label": "组织管理员",
                "initial_teams": [{"id": "tm-a", "name": "团队 A"}],
                "requires_password": True,
                "expires_at": created["invite"]["expires_at"],
            },
        )
        self.assertNotIn(created["invite"]["token"], json.dumps(info))
        self.assertNotIn("token_hash", info)

    def test_get_info_for_existing_account_hides_login_details(self):
        created = self.create_team_invite(team_id="tm-a", email="member@example.com")
        info = invitations.get_invite_info_for_accept(
            self.store, self.main, created["invite"]["token"]
        )
        self.assertTrue(info["valid"])
        self.assertEqual(info["target_type"], "team")
        self.assertEqual(info["team_id"], "tm-a")
        self.assertEqual(info["team_name"], "团队 A")
        self.assertEqual(info["organization_id"], "org-a")
        self.assertEqual(info["organization_name"], "组织 A")
        self.assertFalse(info["requires_password"])
        self.assertNotIn("login_name", info)
        self.assertNotIn("display_name", info)
        self.assertNotIn("member-existing", json.dumps(info))

    def test_get_info_invalid_expired_revoked_used(self):
        for token in (None, "", "bogus"):
            with self.subTest(token=token):
                self.assertEqual(
                    invitations.get_invite_info_for_accept(self.store, self.main, token),
                    {"valid": False, "reason": "invalid"},
                )
        expired = self.create_org_invite(email="expired@example.com")
        self.clock.advance(8 * 24 * 3600)
        self.assertEqual(
            invitations.get_invite_info_for_accept(self.store, self.main, expired["invite"]["token"]),
            {"valid": False, "reason": "expired"},
        )
        self.clock.advance(-8 * 24 * 3600)
        revoked = self.create_org_invite(email="revoked@example.com")
        invitations.revoke_invitation(
            self.store, self.main, self.ctx(self.platform_admin), revoked["invitation"]["id"],
            target_type="organization", organization_id="org-a",
        )
        self.assertEqual(
            invitations.get_invite_info_for_accept(self.store, self.main, revoked["invite"]["token"]),
            {"valid": False, "reason": "invalid"},
        )
        used = self.create_org_invite(email="used@example.com")
        self.accept(used["invite"]["token"], TEST_PASSWORD, "Used")
        self.assertEqual(
            invitations.get_invite_info_for_accept(self.store, self.main, used["invite"]["token"]),
            {"valid": False, "reason": "used"},
        )

    def test_accept_new_account_org_invite_creates_external_and_applies_relations(self):
        created = self.create_org_invite(
            org_id="org-a", email="new-accept@example.com", role="org_member",
            initial_team_ids=["tm-a", "tm-a2"],
        )
        result = self.accept(created["invite"]["token"], TEST_PASSWORD, "New Accept")
        self.assertEqual(
            result,
            {
                "accepted": True,
                "created_account": True,
                "login_name": "new-accept@example.com",
                "provisioning": "applied",
            },
        )
        account = self.store.authenticate_password("new-accept@example.com", TEST_PASSWORD)
        self.assertIsNotNone(account)
        self.assertEqual(account["kind"], "external")
        self.assertEqual(account["login_name"], "new-accept@example.com")
        self.assertEqual(account["display_name"], "New Accept")
        self.assertEqual(account["email"], "new-accept@example.com")
        self.assertIsNotNone(account["email_verified_at"])
        self.assertEqual(account["status"], "active")
        role_rows = self.raw_rows(
            "SELECT role FROM admin_account_roles WHERE account_id=?", (account["id"],)
        )
        self.assertEqual(role_rows, [])
        org_rows = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=?", (account["id"],)
        )
        self.assertEqual(len(org_rows), 1)
        self.assertEqual(org_rows[0]["organization_id"], "org-a")
        self.assertEqual(org_rows[0]["user_role"], "org_member")
        self.assertEqual(int(org_rows[0]["enabled"]), 1)
        team_rows = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? ORDER BY team_id", (account["id"],)
        )
        self.assertEqual([row["team_id"] for row in team_rows], ["tm-a", "tm-a2"])
        self.assertTrue(all(row["role"] == "user" and int(row["enabled"]) == 1 for row in team_rows))
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["idempotency_key"], f"invitation:{created['invitation']['id']}")
        self.assertEqual(job["status"], "applied")
        ops = job["payload"]["ops"]
        self.assertEqual(
            [op["op"] for op in ops],
            ["org.member.upsert", "team.member.upsert", "team.member.upsert"],
        )
        self.assertEqual(ops[0]["organization_id"], "org-a")
        self.assertEqual(ops[0]["user_role"], "org_member")
        self.assertEqual([op["team_id"] for op in ops[1:]], ["tm-a", "tm-a2"])
        payload_text = json.dumps(job["payload"])
        self.assertNotIn(TEST_PASSWORD, payload_text)
        self.assertNotIn(created["invite"]["token"], payload_text)
        self.assertNotIn("new-accept@example.com", payload_text)
        delivered = self.latest_delivery(created["invitation"]["id"])
        self.assertNotIn("new-accept@example.com", json.dumps(job["payload"]))
        self.assertNotIn(created["invite"]["token"], json.dumps(job["payload"]))
        del delivered

    def test_accept_new_account_then_replay_is_idempotent(self):
        created = self.create_org_invite(email="twice@example.com")
        first = self.accept(created["invite"]["token"], TEST_PASSWORD, "Twice")
        self.assertTrue(first["accepted"])
        self.assertEqual(first["provisioning"], "applied")
        calls_before = len(self.runner.calls)
        replay = self.accept(created["invite"]["token"], TEST_PASSWORD, "Twice")
        self.assertEqual(replay, first)
        self.assertEqual(len(self.runner.calls), calls_before)
        self.assertEqual(len(self.raw_rows("SELECT id FROM admin_accounts WHERE login_name='twice@example.com'")), 1)
        jobs = self.raw_rows("SELECT id FROM admin_onboarding_jobs")
        self.assertEqual(len(jobs), 1)

    def test_concurrent_accept_while_job_running_returns_invite_used(self):
        created = self.create_org_invite(email="busy@example.com")

        async def scenario():
            started = asyncio.Event()
            release = asyncio.Event()
            blocking = BlockingChangeFlow(started, release)
            task = asyncio.create_task(invitations.accept_invitation(
                self.store, self.main, created["invite"]["token"], TEST_PASSWORD, "Busy",
                change_flow_module=blocking,
            ))
            await started.wait()
            with self.assertRaises(invitations.InvitationError) as ctx:
                await invitations.accept_invitation(
                    self.store, self.main, created["invite"]["token"], TEST_PASSWORD, "Busy",
                    change_flow_module=blocking,
                )
            release.set()
            first = await task
            return first, ctx.exception

        first, error = asyncio.run(scenario())
        self.assertEqual(first["provisioning"], "applied")
        self.assertEqual(error.code, "invite_used")
        self.assertEqual(error.status, 400)

    def test_consumed_invitation_without_job_still_invite_used(self):
        created = self.create_org_invite(email="nojob@example.com")
        invite_id = created["invitation"]["id"]
        self.raw_exec(
            "UPDATE admin_invitations SET consumed_at=?, updated_at=? WHERE id=?",
            (self.clock.now(), utc_iso(self.clock.now()), invite_id),
        )
        with self.assert_error("invite_used", status=400):
            self.accept(created["invite"]["token"], TEST_PASSWORD, "No Job")

    def test_recovery_rejects_unrelated_token_and_mismatched_job_source(self):
        created = self.create_org_invite(email="source-check@example.com")
        token = created["invite"]["token"]
        failing = FakeRunner(self.keys_db, fail=True)
        failed = self.accept(token, TEST_PASSWORD, "Source Check", runner=failing)
        self.assertEqual(failed["provisioning"], "failed")
        invite_id = created["invitation"]["id"]
        job = self.store.get_onboarding_job_by_source("invitation", invite_id)
        self.assertIsNotNone(job)
        # 无关 token 仍按无效邀请拒绝，不会触达任务恢复。
        with self.assert_error("invite_invalid", status=400):
            self.accept("unrelated-token-value", TEST_PASSWORD, "Unrelated")
        # 幂等键匹配但 source 不匹配：不恢复任务，仍视为已使用。
        self.raw_exec(
            "UPDATE admin_onboarding_jobs SET source_id=? WHERE id=?", ("other-invite", job["id"])
        )
        with self.assert_error("invite_used", status=400):
            self.accept(token, TEST_PASSWORD, "Source Check")
        self.assertEqual(self.store.get_onboarding_job(job["id"])["status"], "failed")

    def test_accept_existing_account_keeps_password_and_global_role(self):
        self.raw_exec(
            "UPDATE admin_accounts SET email_verified_at=? WHERE id=?",
            ("2020-01-01T00:00:00Z", self.existing_org_member),
        )
        before = self.raw_row(
            "SELECT password_hash, login_name, display_name, kind, status FROM admin_accounts WHERE id=?",
            (self.existing_org_member,),
        )
        created = self.create_org_invite(
            org_id="org-a", email="member@example.com", role="org_member",
            initial_team_ids=["tm-a"],
        )
        # 已有账号：忽略传入的非法密码字段
        result = self.accept(created["invite"]["token"], "short")
        self.assertEqual(
            result,
            {
                "accepted": True,
                "created_account": False,
                "login_name": "member-existing",
                "provisioning": "applied",
            },
        )
        after = self.raw_row(
            "SELECT password_hash, login_name, display_name, kind, status, email_verified_at "
            "FROM admin_accounts WHERE id=?",
            (self.existing_org_member,),
        )
        self.assertEqual(after["password_hash"], before["password_hash"])
        self.assertEqual(after["login_name"], before["login_name"])
        self.assertEqual(after["display_name"], before["display_name"])
        self.assertEqual(after["kind"], before["kind"])
        self.assertEqual(after["status"], before["status"])
        self.assertNotEqual(after["email_verified_at"], "2020-01-01T00:00:00Z")
        self.assertIsNotNone(after["email_verified_at"])
        role_row = self.raw_row(
            "SELECT role FROM admin_account_roles WHERE account_id=?", (self.existing_org_member,)
        )
        self.assertEqual(role_row["role"], "org_member")
        self.assertEqual(
            len(self.raw_rows("SELECT id FROM admin_accounts WHERE login_name='member@example.com'")), 0
        )
        team = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'",
            (self.existing_org_member,),
        )
        self.assertEqual(len(team), 1)
        self.assertEqual(team[0]["role"], "user")
        auth_row = self.raw_row(
            "SELECT * FROM admin_invitations WHERE id=?", (created["invitation"]["id"],)
        )
        self.assertEqual(auth_row["account_id"], self.existing_org_member)

    def test_accept_org_invite_existing_org_admin_keeps_role(self):
        created = self.create_org_invite(
            org_id="org-a", email="orgadmin@example.com", role="org_member",
            initial_team_ids=["tm-a"],
        )
        result = self.accept(created["invite"]["token"])
        self.assertEqual(result["provisioning"], "applied")
        self.assertFalse(result["created_account"])
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        self.assertEqual([op["op"] for op in job["payload"]["ops"]], ["team.member.upsert"])
        row = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (self.org_admin_a,),
        )
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["user_role"], "org_admin")
        self.assertEqual(int(row[0]["enabled"]), 1)
        role_row = self.raw_row(
            "SELECT role FROM admin_account_roles WHERE account_id=?", (self.org_admin_a,)
        )
        self.assertEqual(role_row["role"], "org_admin")
        team = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'",
            (self.org_admin_a,),
        )
        self.assertEqual(team[0]["role"], "user")

    def test_accept_org_invite_reenables_disabled_membership_with_invited_role(self):
        disabled_member = self._create_account(
            "disabled-membership", role="org_member",
            email="disabled-membership@example.com",
        )
        self.add_org_member(disabled_member, "org-a", "org_member", enabled=0)
        promoted = self.create_org_invite(
            org_id="org-a", email="disabled-membership@example.com", role="org_admin",
        )
        result = self.accept(promoted["invite"]["token"])
        self.assertEqual(result["provisioning"], "applied")
        self.assertEqual(self.store.get_invitation(promoted["invitation"]["id"])["status"], "accepted")
        self.assertFalse(result["created_account"])
        job = self.store.get_onboarding_job_by_source("invitation", promoted["invitation"]["id"])
        self.assertEqual([op["op"] for op in job["payload"]["ops"]], ["org.member.upsert"])
        self.assertEqual(job["payload"]["ops"][0]["user_role"], "org_admin")
        self.assertTrue(job["payload"]["ops"][0]["enabled"])
        row = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (disabled_member,),
        )
        self.assertEqual(len(row), 1)
        self.assertEqual(int(row[0]["enabled"]), 1)
        self.assertEqual(row[0]["user_role"], "org_admin")
        global_role = self.raw_row(
            "SELECT role FROM admin_account_roles WHERE account_id=?", (disabled_member,)
        )
        self.assertEqual(global_role["role"], "org_member")
        self.assertEqual(self.store.get_invitation(promoted["invitation"]["id"])["status"], "accepted")

        disabled_member_2 = self._create_account(
            "disabled-membership-2", role="org_member",
            email="disabled-membership-2@example.com",
        )
        self.add_org_member(disabled_member_2, "org-a", "org_admin", enabled=0)
        with_teams = self.create_org_invite(
            org_id="org-a", email="disabled-membership-2@example.com", role="org_member",
            initial_team_ids=["tm-a"],
        )
        result2 = self.accept(with_teams["invite"]["token"])
        self.assertEqual(result2["provisioning"], "applied")
        job2 = self.store.get_onboarding_job_by_source(
            "invitation", with_teams["invitation"]["id"]
        )
        ops2 = job2["payload"]["ops"]
        self.assertEqual(
            [op["op"] for op in ops2],
            ["org.member.upsert", "team.member.upsert"],
        )
        self.assertEqual(ops2[0]["user_role"], "org_member")
        self.assertTrue(ops2[0]["enabled"])
        self.assertEqual(ops2[1]["team_id"], "tm-a")
        self.assertEqual(ops2[1]["role"], "user")
        row2 = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (disabled_member_2,),
        )
        self.assertEqual(int(row2[0]["enabled"]), 1)
        self.assertEqual(row2[0]["user_role"], "org_member")
        team2 = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'",
            (disabled_member_2,),
        )
        self.assertEqual(team2[0]["role"], "user")
        self.assertEqual(self.store.get_invitation(with_teams["invitation"]["id"])["status"], "accepted")

    def test_accept_team_invite_disabled_org_membership_rules(self):
        disabled_member = self._create_account(
            "disabled-team-membership", role="org_member",
            email="disabled-team-membership@example.com",
        )
        self.add_org_member(disabled_member, "org-a", "org_member", enabled=0)
        # 团队管理员不能借团队邀请新增/恢复组织成员关系
        with self.assert_error("out_of_scope", status=403):
            self.create_team_invite(
                team_id="tm-a", email="disabled-team-membership@example.com",
                actor=self.team_admin_a,
            )
        # 组织管理员可为本组织团队补写启用成员关系（停用视为当前非成员）
        created = self.create_team_invite(
            team_id="tm-a", email="disabled-team-membership@example.com",
            role="user", actor=self.org_admin_a,
        )
        result = self.accept(created["invite"]["token"])
        self.assertEqual(result["provisioning"], "applied")
        self.assertFalse(result["created_account"])
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        self.assertEqual(
            [op["op"] for op in job["payload"]["ops"]],
            ["org.member.upsert", "team.member.upsert"],
        )
        self.assertEqual(job["payload"]["ops"][0]["user_role"], "org_member")
        self.assertTrue(job["payload"]["ops"][0]["enabled"])
        org_row = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (disabled_member,),
        )
        self.assertEqual(int(org_row[0]["enabled"]), 1)
        self.assertEqual(org_row[0]["user_role"], "org_member")
        team_row = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'",
            (disabled_member,),
        )
        self.assertEqual(team_row[0]["role"], "user")
        self.assertEqual(self.store.get_invitation(created["invitation"]["id"])["status"], "accepted")

    def test_accept_target_disabled_after_creation_fails_closed(self):
        org_invite = self.create_org_invite(org_id="org-a", email="disabled-org@example.com")
        self.keys_exec("UPDATE organizations SET enabled=0 WHERE id='org-a'")
        self.assertEqual(
            invitations.get_invite_info_for_accept(
                self.store, self.main, org_invite["invite"]["token"]
            ),
            {"valid": False, "reason": "invalid"},
        )
        with self.assert_error("invite_invalid", status=400):
            self.accept(org_invite["invite"]["token"], TEST_PASSWORD, "Disabled Org")
        row = self.raw_row(
            "SELECT consumed_at FROM admin_invitations WHERE id=?",
            (org_invite["invitation"]["id"],),
        )
        self.assertIsNone(row["consumed_at"])
        self.keys_exec("UPDATE organizations SET enabled=1 WHERE id='org-a'")
        team_invite = self.create_team_invite(team_id="tm-a", email="disabled-team@example.com")
        self.keys_exec("UPDATE teams SET enabled=0 WHERE id='tm-a'")
        self.assertEqual(
            invitations.get_invite_info_for_accept(
                self.store, self.main, team_invite["invite"]["token"]
            ),
            {"valid": False, "reason": "invalid"},
        )
        with self.assert_error("invite_invalid", status=400):
            self.accept(team_invite["invite"]["token"], TEST_PASSWORD, "Disabled Team")
        row2 = self.raw_row(
            "SELECT consumed_at FROM admin_invitations WHERE id=?",
            (team_invite["invitation"]["id"],),
        )
        self.assertIsNone(row2["consumed_at"])

    def test_accept_team_invite_new_account_adds_org_membership_for_org_team(self):
        created = self.create_team_invite(
            team_id="tm-a", email="team-new@example.com", role="admin"
        )
        result = self.accept(created["invite"]["token"], TEST_PASSWORD, "Team New")
        self.assertTrue(result["accepted"])
        self.assertTrue(result["created_account"])
        self.assertEqual(result["provisioning"], "applied")
        account = self.store.authenticate_password("team-new@example.com", TEST_PASSWORD)
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        self.assertEqual(
            [op["op"] for op in job["payload"]["ops"]],
            ["org.member.upsert", "team.member.upsert"],
        )
        self.assertEqual(job["payload"]["ops"][0]["organization_id"], "org-a")
        self.assertEqual(job["payload"]["ops"][0]["user_role"], "org_member")
        self.assertEqual(job["payload"]["ops"][1]["role"], "admin")
        team = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'", (account["id"],)
        )
        self.assertEqual(team[0]["role"], "admin")

    def test_accept_team_invite_by_team_admin_preserves_existing_org_role(self):
        result = self.accept(
            self.create_team_invite(
                team_id="tm-a", email="member@example.com", role="user", actor=self.team_admin_a
            )["invite"]["token"],
            display_name=None,
        )
        self.assertFalse(result["created_account"])
        self.assertEqual(result["provisioning"], "applied")
        self.assertEqual(result["login_name"], "member-existing")
        job = self.store.get_onboarding_job_by_source(
            "invitation",
            self.raw_row(
                "SELECT id FROM admin_invitations WHERE email='member@example.com' ORDER BY rowid DESC"
            )["id"],
        )
        # 目标已是组织成员，不重复写组织成员关系
        self.assertEqual([op["op"] for op in job["payload"]["ops"]], ["team.member.upsert"])
        org_row = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (self.existing_org_member,),
        )
        self.assertEqual(org_row[0]["user_role"], "org_member")

    def test_accept_team_invite_org_admin_adds_org_membership_for_non_member(self):
        existing_no_org = self.existing_no_org
        created = self.create_team_invite(
            team_id="tm-a", email="noorg@example.com", actor=self.org_admin_a
        )
        result = self.accept(created["invite"]["token"])
        self.assertEqual(result["provisioning"], "applied")
        self.assertFalse(result["created_account"])
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        self.assertEqual(
            [op["op"] for op in job["payload"]["ops"]],
            ["org.member.upsert", "team.member.upsert"],
        )
        org_row = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (existing_no_org,),
        )
        self.assertEqual(len(org_row), 1)
        self.assertEqual(org_row[0]["user_role"], "org_member")

    def test_accept_standalone_team_invite_new_account_has_only_team_membership(self):
        created = self.create_team_invite(team_id="tm-standalone", email="solo-accept@example.com")
        result = self.accept(created["invite"]["token"], TEST_PASSWORD, "Solo")
        self.assertEqual(result["provisioning"], "applied")
        account = self.store.authenticate_password("solo-accept@example.com", TEST_PASSWORD)
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        self.assertEqual([op["op"] for op in job["payload"]["ops"]], ["team.member.upsert"])
        self.assertNotIn("organization_id", job["payload"]["ops"][0])
        self.assertEqual(
            self.keys_rows("SELECT * FROM organization_memberships WHERE user_id=?", (account["id"],)),
            [],
        )
        team = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-standalone'",
            (account["id"],),
        )
        self.assertEqual(team[0]["role"], "user")

    def test_accept_org_invite_without_initial_teams_only_org_membership(self):
        created = self.create_org_invite(email="onlyorg@example.com", initial_team_ids=[])
        result = self.accept(created["invite"]["token"], TEST_PASSWORD)
        self.assertEqual(result["provisioning"], "applied")
        account = self.store.authenticate_password("onlyorg@example.com", TEST_PASSWORD)
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        self.assertEqual([op["op"] for op in job["payload"]["ops"]], ["org.member.upsert"])
        self.assertEqual(
            self.keys_rows("SELECT * FROM team_memberships WHERE user_id=?", (account["id"],)), []
        )

    def test_accept_rejects_revoked_expired_and_resend_old_token(self):
        revoked = self.create_org_invite(email="rev@example.com")
        invitations.revoke_invitation(
            self.store, self.main, self.ctx(self.platform_admin), revoked["invitation"]["id"],
            target_type="organization", organization_id="org-a",
        )
        with self.assert_error("invite_invalid", status=400):
            self.accept(revoked["invite"]["token"], TEST_PASSWORD)
        expired = self.create_org_invite(email="exp@example.com")
        self.clock.advance(8 * 24 * 3600)
        with self.assert_error("invite_expired", status=400):
            self.accept(expired["invite"]["token"], TEST_PASSWORD)
        self.clock.advance(-8 * 24 * 3600)
        old = self.create_org_invite(email="resend-old@example.com")
        resent = invitations.resend_invitation(
            self.store, self.main, self.ctx(self.platform_admin), old["invitation"]["id"],
            target_type="organization", organization_id="org-a",
        )
        with self.assert_error("invite_invalid", status=400):
            self.accept(old["invite"]["token"], TEST_PASSWORD)
        result = self.accept(resent["invite"]["token"], TEST_PASSWORD, "Resent")
        self.assertEqual(result["provisioning"], "applied")
        self.assertIsNotNone(self.store.authenticate_password("resend-old@example.com", TEST_PASSWORD))

    def test_accept_invalid_token(self):
        for token in (None, "", "bogus-token"):
            with self.subTest(token=token):
                with self.assert_error("invite_invalid", status=400):
                    self.accept(token, TEST_PASSWORD)

    def test_accept_new_account_password_policy_and_token_not_consumed(self):
        created = self.create_org_invite(email="weak@example.com")
        token = created["invite"]["token"]
        for password in (None, "", "short"):
            with self.subTest(password=password):
                with self.assert_error("password_policy", status=400):
                    self.accept(token, password, "Weak")
        row = self.raw_row("SELECT consumed_at FROM admin_invitations WHERE id=?", (created["invitation"]["id"],))
        self.assertIsNone(row["consumed_at"])
        self.assertIsNone(self.store.find_account_by_email("weak@example.com"))
        result = self.accept(token, TEST_PASSWORD, "Strong")
        self.assertEqual(result["provisioning"], "applied")

    def test_accept_display_name_rules(self):
        empty = self.create_org_invite(email="display-empty@example.com")
        result = self.accept(empty["invite"]["token"], TEST_PASSWORD, "   ")
        self.assertTrue(result["accepted"])
        account = self.store.authenticate_password("display-empty@example.com", TEST_PASSWORD)
        self.assertEqual(account["display_name"], "display-empty")
        bad = self.create_org_invite(email="display-bad@example.com")
        for name in ("x" * 65, "bad\x01name", 123):
            with self.subTest(name=name):
                with self.assert_error("invalid_display_name", status=400):
                    self.accept(bad["invite"]["token"], TEST_PASSWORD, name)
        row = self.raw_row("SELECT consumed_at FROM admin_invitations WHERE id=?", (bad["invitation"]["id"],))
        self.assertIsNone(row["consumed_at"])

    def test_accept_rejects_disabled_existing_account(self):
        created = self.create_org_invite(email="disabled@example.com")
        info = invitations.get_invite_info_for_accept(self.store, self.main, created["invite"]["token"])
        self.assertEqual(info, {"valid": False, "reason": "invalid"})
        with self.assert_error("invite_invalid", status=400):
            self.accept(created["invite"]["token"], TEST_PASSWORD)
        row = self.raw_row("SELECT consumed_at FROM admin_invitations WHERE id=?", (created["invitation"]["id"],))
        self.assertIsNone(row["consumed_at"])
        self.assertEqual(
            self.raw_row("SELECT status FROM admin_accounts WHERE id=?", (self.existing_disabled,))["status"],
            "disabled",
        )

    def test_accept_email_case_insensitive_existing_account(self):
        # 权威邮箱大小写不敏感匹配已有账号
        self.raw_exec(
            "UPDATE admin_accounts SET email='MixedCase@Example.COM' WHERE id=?",
            (self.existing_org_member,),
        )
        created = self.create_org_invite(email="mixedcase@example.com")
        info = invitations.get_invite_info_for_accept(self.store, self.main, created["invite"]["token"])
        self.assertFalse(info["requires_password"])
        result = self.accept(created["invite"]["token"])
        self.assertFalse(result["created_account"])

    def test_accept_concurrent_consume_only_one_succeeds(self):
        created = self.create_org_invite(email="race@example.com", initial_team_ids=["tm-a"])
        token = created["invite"]["token"]

        def worker():
            store = OnboardingStore(self.admin_db, now_fn=self.clock)
            return asyncio.run(
                invitations.accept_invitation(
                    store, self.main, token, TEST_PASSWORD, "Race", runner=FakeRunner(self.keys_db)
                )
            )

        successes: list[dict] = []
        failures: list[invitations.InvitationError] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            for future in futures:
                try:
                    successes.append(future.result())
                except invitations.InvitationError as exc:
                    failures.append(exc)
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].code, "invite_used")
        self.assertEqual(
            len(self.raw_rows("SELECT id FROM admin_accounts WHERE login_name='race@example.com'")), 1
        )
        jobs = self.raw_rows("SELECT id FROM admin_onboarding_jobs")
        self.assertEqual(len(jobs), 1)
        account = self.store.find_account_by_email("race@example.com")
        memberships = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'", (account["id"],)
        )
        self.assertEqual(len(memberships), 1)

    def test_accept_old_account_invitation_compatibility(self):
        account, invite = self.store.create_account(
            "legacy-user", "internal", "Legacy User", created_by="bootstrap", invite=True
        )
        info = invitations.get_invite_info_for_accept(self.store, self.main, invite["token"])
        self.assertTrue(info["valid"])
        self.assertEqual(info["target_type"], "account")
        self.assertEqual(info["login_name"], "legacy-user")
        self.assertEqual(info["display_name"], "Legacy User")
        self.assertEqual(info["account_id"], account["id"])
        self.assertTrue(info["requires_password"])
        with self.assert_error("password_policy", status=400):
            self.accept(invite["token"], None)
        result = self.accept(invite["token"], TEST_PASSWORD)
        self.assertEqual(result, {"activated": True, "login_name": "legacy-user"})
        self.assertIsNotNone(AccountAuthHelper.login(self.store, "legacy-user", TEST_PASSWORD))
        with self.assert_error("invite_used", status=400):
            self.accept(invite["token"], TEST_PASSWORD)
        expired_account, expired_invite = self.store.create_account(
            "legacy-expired", "internal", "Legacy Expired", created_by="bootstrap", invite=True
        )
        del expired_account
        self.clock.advance(8 * 24 * 3600)
        with self.assert_error("invite_expired", status=400):
            self.accept(expired_invite["token"], TEST_PASSWORD)

    def test_accept_audit_does_not_contain_token_or_password(self):
        created = self.create_org_invite(email="audit@example.com")
        token = created["invite"]["token"]
        self.accept(token, TEST_PASSWORD, "Audit")
        rows = self.raw_rows("SELECT * FROM admin_auth_events ORDER BY id")
        blob = json.dumps([dict(row) for row in rows])
        self.assertNotIn(token, blob)
        self.assertNotIn(TEST_PASSWORD, blob)
        self.assertIn("invitation_accepted", {row["event"] for row in rows})

    def test_provisioning_failure_keeps_account_and_invitation_failed(self):
        failing = FakeRunner(self.keys_db, fail=True)
        created = self.create_org_invite(email="provision-fail@example.com", initial_team_ids=["tm-a"])
        token = created["invite"]["token"]
        result = self.accept(token, TEST_PASSWORD, "Provision Fail", runner=failing)
        self.assertTrue(result["accepted"])
        self.assertTrue(result["created_account"])
        self.assertEqual(result["provisioning"], "failed")
        inv_id = created["invitation"]["id"]
        invitation = self.store.get_invitation(inv_id)
        self.assertEqual(invitation["status"], "failed")
        self.assertEqual(invitation["job_last_error"], "provisioning_apply_failed")
        self.assertIsNotNone(self.store.find_account_by_email("provision-fail@example.com"))
        # 仍失败时重开链接：重跑同一任务但仍失败，不重复建号
        still_failed = self.accept(token, TEST_PASSWORD, "Provision Fail", runner=failing)
        self.assertTrue(still_failed["accepted"])
        self.assertEqual(still_failed["provisioning"], "failed")
        self.assertEqual(
            len(self.raw_rows("SELECT id FROM admin_accounts WHERE login_name='provision-fail@example.com'")), 1
        )
        # 恢复可用后重开链接：自动恢复并成功
        recovered = self.accept(token, TEST_PASSWORD, "Provision Fail")
        self.assertTrue(recovered["accepted"])
        self.assertTrue(recovered["created_account"])
        self.assertEqual(recovered["provisioning"], "applied")
        self.assertEqual(recovered["login_name"], "provision-fail@example.com")
        self.assertEqual(self.store.get_invitation(inv_id)["status"], "accepted")
        self.assertEqual(
            len(self.raw_rows("SELECT id FROM admin_accounts WHERE login_name='provision-fail@example.com'")), 1
        )
        jobs = self.raw_rows(
            "SELECT id, status, attempts FROM admin_onboarding_jobs WHERE source_id=?", (inv_id,),
        )
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["status"], "applied")
        listed = invitations.list_invitations(
            self.store, self.main, self.ctx(self.platform_admin),
            target_type="organization", organization_id="org-a",
        )
        accepted_item = next(item for item in listed if item["id"] == inv_id)
        self.assertEqual(accepted_item["status"], "accepted")
        self.assertIsNone(accepted_item["error"])


class AccountAuthHelper:
    @staticmethod
    def login(store: AuthStore, login_name: str, password: str):
        return store.authenticate_password(login_name, password)


# ── T029：任务接入、失败恢复与重试 ─────────────────────────────────


class InvitationRetryTests(InvitationFixture):
    def test_retry_after_failed_job_applies_once_and_is_idempotent(self):
        partial = FakeRunner(self.keys_db, fail_after_write=True)
        created = self.create_org_invite(
            email="retry-ok@example.com", initial_team_ids=["tm-a"]
        )
        inv_id = created["invitation"]["id"]
        result = self.accept(created["invite"]["token"], TEST_PASSWORD, "Retry", runner=partial)
        self.assertEqual(result["provisioning"], "failed")
        account = self.store.find_account_by_email("retry-ok@example.com")
        self.assertIsNotNone(account)
        self.assertEqual(self.store.get_invitation(inv_id)["status"], "failed")
        # 部分写入：组织成员关系已存在，团队成员关系可能已写入
        success = FakeRunner(self.keys_db)
        retried = self.retry(inv_id, ctx=self.ctx(self.platform_admin), runner=success)
        self.assertTrue(retried["ok"])
        self.assertEqual(retried["provisioning"], "applied")
        self.assertEqual(retried["invitation_status"], "accepted")
        self.assertEqual(self.store.get_invitation(inv_id)["status"], "accepted")
        self.assertEqual(len(success.calls), 1)
        # 再次重试已 applied 任务不重跑
        again = self.retry(inv_id, ctx=self.ctx(self.platform_admin), runner=success)
        self.assertEqual(again["provisioning"], "applied")
        self.assertEqual(len(success.calls), 1)
        self.assertEqual(
            len(self.raw_rows("SELECT id FROM admin_accounts WHERE login_name='retry-ok@example.com'")), 1
        )
        jobs = self.raw_rows("SELECT id FROM admin_onboarding_jobs WHERE source_id=?", (inv_id,))
        self.assertEqual(len(jobs), 1)
        org_rows = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (account["id"],),
        )
        self.assertEqual(len(org_rows), 1)
        team_rows = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'",
            (account["id"],),
        )
        self.assertEqual(len(team_rows), 1)
        self.assertEqual(len(partial.calls), 1)

    def test_retry_only_allows_failed_or_pending_and_requires_admin(self):
        created = self.create_org_invite(email="retry-auth@example.com")
        inv_id = created["invitation"]["id"]
        # 尚未接受、没有任务：平台超管与有范围组织管理员均按状态 409 拒绝
        for actor in (self.platform_admin, self.org_admin_a):
            with self.subTest(actor=actor):
                with self.assert_error("invite_state_conflict", status=409):
                    self.retry(inv_id, ctx=self.ctx(actor))
        # 接受但失败
        failing = FakeRunner(self.keys_db, fail=True)
        self.accept(created["invite"]["token"], TEST_PASSWORD, "Auth", runner=failing)
        # #543：服务层不再限定平台超管，按目标邀请范围授权；范围外角色仍 403
        for actor in (self.ops_account, self.machine_account):
            with self.subTest(actor=actor):
                with self.assert_error("out_of_scope", status=403):
                    self.retry(inv_id, ctx=self.ctx(actor))
        by_org_admin = self.retry(
            inv_id, ctx=self.ctx(self.org_admin_a), runner=FakeRunner(self.keys_db)
        )
        self.assertEqual(by_org_admin["provisioning"], "applied")
        self.assertEqual(by_org_admin["invitation_status"], "accepted")
        ok = self.retry(inv_id, ctx=self.ctx(self.platform_admin), runner=FakeRunner(self.keys_db))
        self.assertEqual(ok["provisioning"], "applied")

    def test_retry_revoked_invitation_with_job_fails_safe(self):
        created = self.create_org_invite(email="revoked-job@example.com")
        inv_id = created["invitation"]["id"]
        self.raw_exec(
            "UPDATE admin_invitations SET revoked_at=?, updated_at=? WHERE id=?",
            (self.clock.now(), utc_iso(self.clock.now()), inv_id),
        )
        self.store.get_or_create_onboarding_job(
            "invitation", inv_id,
            {"schema_version": 1, "account_id": "u-ghost", "ops": []},
        )
        runner = FakeRunner(self.keys_db)
        with self.assert_error("invite_state_conflict", status=409):
            self.retry(inv_id, ctx=self.ctx(self.platform_admin), runner=runner)
        self.assertEqual(runner.calls, [])

    def test_retry_corrupt_payload_reports_stable_error_code(self):
        created = self.create_org_invite(email="corrupt@example.com")
        inv_id = created["invitation"]["id"]
        self.accept(
            created["invite"]["token"], TEST_PASSWORD, "Corrupt",
            runner=FakeRunner(self.keys_db, fail=True),
        )
        self.raw_exec(
            "UPDATE admin_onboarding_jobs SET payload_json=? WHERE source_id=?",
            ("{not-json secret-value", inv_id),
        )
        result = self.retry(inv_id, ctx=self.ctx(self.platform_admin), runner=FakeRunner(self.keys_db))
        self.assertEqual(result["provisioning"], "failed")
        self.assertEqual(result["error"], "onboarding_job_payload_invalid")
        serialized = json.dumps(result)
        self.assertNotIn("secret-value", serialized)
        self.assertNotIn("SQL", serialized)
        self.assertEqual(self.store.get_invitation(inv_id)["status"], "failed")

    def test_concurrent_retry_runs_job_once(self):
        created = self.create_org_invite(email="concurrent-retry@example.com", initial_team_ids=["tm-a"])
        inv_id = created["invitation"]["id"]
        self.accept(
            created["invite"]["token"], TEST_PASSWORD, "Concurrent",
            runner=FakeRunner(self.keys_db, fail=True),
        )

        async def scenario():
            started = asyncio.Event()
            release = asyncio.Event()
            blocking = BlockingChangeFlow(started, release)
            task1 = asyncio.create_task(
                invitations.retry_invitation_job(
                    self.store, self.main, inv_id, ctx=self.ctx(self.platform_admin),
                    change_flow_module=blocking,
                )
            )
            await started.wait()
            second = await invitations.retry_invitation_job(
                self.store, self.main, inv_id, ctx=self.ctx(self.platform_admin),
                change_flow_module=blocking,
            )
            release.set()
            first = await task1
            return first, second, blocking

        first, second, blocking = asyncio.run(scenario())
        self.assertEqual(first["provisioning"], "applied")
        self.assertEqual(second["provisioning"], "pending")
        self.assertEqual(len(blocking.calls), 1)
        self.assertEqual(self.store.get_invitation(inv_id)["status"], "accepted")

    def test_retry_by_job_id(self):
        created = self.create_org_invite(email="byjobid@example.com")
        self.accept(
            created["invite"]["token"], TEST_PASSWORD, "By Job",
            runner=FakeRunner(self.keys_db, fail=True),
        )
        job = self.store.get_onboarding_job_by_source("invitation", created["invitation"]["id"])
        result = self.retry(job_id=job["id"], ctx=self.ctx(self.platform_admin))
        self.assertEqual(result["provisioning"], "applied")
        self.assertEqual(result["job_id"], job["id"])
        self.assertEqual(result["invitation_id"], created["invitation"]["id"])

    def test_invitation_audit_failure_rolls_back_create_resend_and_revoke(self):
        ctx = self.ctx(self.platform_admin)
        with mock.patch.object(
            self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down"),
        ):
            with self.assertRaises(invitations.InvitationError) as create_ctx:
                invitations.create_invitation(
                    self.store, self.main, ctx, target_type="organization",
                    email="atomic-create@example.com", organization_id="org-a", role="org_member",
                )
        self.assertEqual(create_ctx.exception.code, "invitation_unavailable")
        self.assertEqual(create_ctx.exception.status, 503)
        self.assertEqual(
            len(self.raw_rows("SELECT id FROM admin_invitations WHERE email='atomic-create@example.com'")), 0,
        )

        created = self.create_org_invite(email="atomic-resend@example.com")
        old_id = created["invitation"]["id"]
        with mock.patch.object(
            self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down"),
        ):
            with self.assertRaises(invitations.InvitationError) as resend_ctx:
                invitations.resend_invitation(
                    self.store, self.main, ctx, old_id,
                    target_type="organization", organization_id="org-a",
                )
        self.assertEqual(resend_ctx.exception.code, "invitation_unavailable")
        rows = self.raw_rows(
            "SELECT id, revoked_at, consumed_at FROM admin_invitations WHERE email='atomic-resend@example.com'",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], old_id)
        self.assertIsNone(rows[0]["revoked_at"])
        self.assertIsNone(rows[0]["consumed_at"])

        with mock.patch.object(
            self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down"),
        ):
            with self.assertRaises(invitations.InvitationError) as revoke_ctx:
                invitations.revoke_invitation(
                    self.store, self.main, ctx, old_id,
                    target_type="organization", organization_id="org-a",
                )
        self.assertEqual(revoke_ctx.exception.code, "invitation_unavailable")
        self.assertIsNone(self.store.get_invitation(old_id)["revoked_at"])

    def test_all_invitation_audit_details_exclude_tokens_and_passwords(self):
        created = self.create_org_invite(email="audit-all@example.com")
        token = created["invite"]["token"]
        self.accept(token, TEST_PASSWORD, "Audit All")
        second = self.create_org_invite(email="audit-revoke@example.com")
        self.accept(second["invite"]["token"], TEST_PASSWORD, "Audit Revoke")
        # 已消费的邀请不可撤销：另建一个未消费邀请验证撤销审计
        third = self.create_org_invite(email="audit-revoke2@example.com")
        invitations.revoke_invitation(
            self.store, self.main, self.ctx(self.platform_admin), third["invitation"]["id"],
            target_type="organization", organization_id="org-a",
        )
        rows = self.raw_rows("SELECT * FROM admin_auth_events ORDER BY id")
        blob = json.dumps([dict(row) for row in rows], ensure_ascii=False, default=str)
        for secret in (
            token, second["invite"]["token"], third["invite"]["token"], TEST_PASSWORD,
        ):
            self.assertNotIn(secret, blob)
        for inv_row in self.raw_rows("SELECT token_hash FROM admin_invitations"):
            self.assertNotIn(inv_row["token_hash"], blob)
        self.assertNotIn("$argon2id$", blob)
        events = {row["event"] for row in rows}
        self.assertIn("invitation_created", events)
        self.assertIn("invitation_revoked", events)
        self.assertIn("invitation_accepted", events)


# ── T030：组织/团队邀请接口与全生命周期 ─────────────────────────────


class InvitationRoutesTests(InvitationFixture):
    def setUp(self):
        super().setUp()
        self.app = FastAPI()
        self.app.include_router(invitation_routes.router)
        self.session_ctx: dict | None = self.ctx(self.platform_admin)
        self.patches = [
            mock.patch.object(admin_main, "_get_auth_store", return_value=self.store),
            mock.patch.object(admin_main, "_session", side_effect=lambda request: self.session_ctx),
            mock.patch.object(admin_main, "ADMIN_DB", self.admin_db),
            mock.patch.object(admin_main, "KEYS_DB", self.keys_db),
            mock.patch.object(admin_main, "_role_of", side_effect=lambda account_id: self.roles.get(account_id)),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        super().tearDown()

    def call(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://test"
            ) as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(run())

    def test_org_invitation_routes_create_list_resend_revoke(self):
        self.configure_mail()
        self.session_ctx = self.ctx(self.org_admin_a)
        created = self.call(
            "POST", "/api/organizations/org-a/invitations",
            json={"email": "Route@Example.com", "role": "org_member", "initial_team_ids": ["tm-a"]},
        )
        self.assertEqual(created.status_code, 200, created.text)
        body = created.json()
        self.assertEqual(body["invitation"]["email"], "route@example.com")
        self.assertEqual(body["invitation"]["target_type"], "organization")
        self.assertEqual(body["invitation"]["initial_team_ids"], ["tm-a"])
        self.assertEqual(body["invitation"]["status"], "pending")
        self.assertTrue(body["invite"]["token"])
        self.assertEqual(
            body["invite"]["link"], "/accept-invite#token=" + urllib.parse.quote(body["invite"]["token"], safe="")
        )
        self.assertEqual(body["delivery"]["status"], "pending")
        inv_id = body["invitation"]["id"]
        token = body["invite"]["token"]
        listed = self.call("GET", "/api/organizations/org-a/invitations")
        self.assertEqual(listed.status_code, 200, listed.text)
        items = listed.json()["invitations"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], inv_id)
        self.assertEqual(items[0]["delivery"]["status"], "pending")
        self.assertNotIn(token, listed.text)
        self.assertNotIn("token_hash", listed.text)
        resent = self.call("POST", f"/api/organizations/org-a/invitations/{inv_id}/resend")
        self.assertEqual(resent.status_code, 200, resent.text)
        new_body = resent.json()
        self.assertNotEqual(new_body["invitation"]["id"], inv_id)
        self.assertNotEqual(new_body["invite"]["token"], token)
        self.assertEqual(
            invitations.get_invite_info_for_accept(self.store, self.main, token),
            {"valid": False, "reason": "invalid"},
        )
        revoked = self.call(
            "POST", f"/api/organizations/org-a/invitations/{new_body['invitation']['id']}/revoke"
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()["invitation"]["status"], "revoked")
        self.assertNotIn(new_body["invite"]["token"], revoked.text)
        repeat = self.call(
            "POST", f"/api/organizations/org-a/invitations/{new_body['invitation']['id']}/revoke"
        )
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(repeat.json()["invitation"]["status"], "revoked")

    def test_org_routes_scope_enforcement_and_no_leak(self):
        self.session_ctx = self.ctx(self.org_admin_a)
        responses = []
        for org_id in ("org-b", "org-missing"):
            with self.subTest(org_id=org_id):
                create = self.call(
                    "POST", f"/api/organizations/{org_id}/invitations",
                    json={"email": "x@example.com", "role": "org_member"},
                )
                self.assertEqual(create.status_code, 403)
                self.assertEqual(create.json()["error"], "out_of_scope")
                listed = self.call("GET", f"/api/organizations/{org_id}/invitations")
                self.assertEqual(listed.status_code, 403)
                self.assertEqual(listed.json()["error"], "out_of_scope")
                responses.append((create.status_code, create.json()))
        self.assertEqual(responses[0], responses[1])
        for actor in (self.ops_account, self.org_member_a, self.machine_account):
            with self.subTest(actor=actor):
                self.session_ctx = self.ctx(actor)
                denied = self.call("GET", "/api/organizations/org-a/invitations")
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(denied.json()["error"], "out_of_scope")

    def test_team_invitation_routes_and_scope(self):
        self.configure_mail()
        self.session_ctx = self.ctx(self.team_admin_a)
        existing = self.call(
            "POST", "/api/teams/tm-a/invitations",
            json={"email": "member@example.com", "role": "user"},
        )
        self.assertEqual(existing.status_code, 200, existing.text)
        self.assertEqual(existing.json()["invitation"]["organization_id"], "org-a")
        new_email = self.call(
            "POST", "/api/teams/tm-a/invitations",
            json={"email": "brandnew@example.com", "role": "user"},
        )
        self.assertEqual(new_email.status_code, 403)
        self.assertEqual(new_email.json()["error"], "out_of_scope")
        cross = self.call("GET", "/api/teams/tm-b/invitations")
        self.assertEqual(cross.status_code, 403)
        # 组织管理员可为本组织团队邀请新邮箱，跨组织拒绝
        self.session_ctx = self.ctx(self.org_admin_a)
        org_create = self.call(
            "POST", "/api/teams/tm-a/invitations",
            json={"email": "new-org-team@example.com", "role": "admin"},
        )
        self.assertEqual(org_create.status_code, 200, org_create.text)
        denied = self.call("POST", "/api/teams/tm-b/invitations", json={"email": "x@example.com", "role": "user"})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"], "out_of_scope")
        # 非管理员团队成员与其他角色拒绝
        for actor in (self.org_member_not_admin, self.ops_account):
            with self.subTest(actor=actor):
                self.session_ctx = self.ctx(actor)
                denied_read = self.call("GET", "/api/teams/tm-a/invitations")
                self.assertEqual(denied_read.status_code, 403)
                self.assertEqual(denied_read.json()["error"], "out_of_scope")

    def test_team_list_resend_revoke_routes(self):
        self.configure_mail()
        self.session_ctx = self.ctx(self.platform_admin)
        created = self.call(
            "POST", "/api/teams/tm-a/invitations",
            json={"email": "team-route@example.com", "role": "admin"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        inv_id = created.json()["invitation"]["id"]
        listed = self.call("GET", "/api/teams/tm-a/invitations")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["invitations"][0]["id"], inv_id)
        self.assertNotIn(created.json()["invite"]["token"], listed.text)
        resent = self.call("POST", f"/api/teams/tm-a/invitations/{inv_id}/resend")
        self.assertEqual(resent.status_code, 200, resent.text)
        new_id = resent.json()["invitation"]["id"]
        self.assertNotEqual(new_id, inv_id)
        revoked = self.call("POST", f"/api/teams/tm-a/invitations/{new_id}/revoke")
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(revoked.json()["invitation"]["status"], "revoked")

    def test_unauthenticated_and_db_unavailable(self):
        self.session_ctx = None
        denied = self.call("GET", "/api/organizations/org-a/invitations")
        self.assertEqual(denied.status_code, 401)
        self.session_ctx = self.ctx(self.platform_admin)
        with mock.patch.object(admin_main, "_get_auth_store", return_value=None):
            unavailable = self.call("GET", "/api/organizations/org-a/invitations")
        self.assertEqual(unavailable.status_code, 503)

    def test_special_path_characters_do_not_500(self):
        self.session_ctx = self.ctx(self.platform_admin)
        for path in (
            "/api/organizations/org-a/invitations/bad%20id%21/revoke",
            "/api/organizations/org%2Fx/invitations",
            "/api/organizations/%E4%B8%AD%E6%96%87/invitations",
            "/api/teams/tm%2Fx/invitations",
        ):
            with self.subTest(path=path):
                response = self.call("POST" if path.endswith("/revoke") or "/invitations" in path else "GET", path)
                self.assertLess(response.status_code, 500, response.text)

    def test_invalid_payloads_map_to_stable_errors(self):
        self.session_ctx = self.ctx(self.platform_admin)
        bad_email = self.call(
            "POST", "/api/organizations/org-a/invitations",
            json={"email": "bad", "role": "org_member"},
        )
        self.assertEqual(bad_email.status_code, 422)
        self.assertEqual(bad_email.json()["error"], "invalid_email")
        bad_role = self.call(
            "POST", "/api/organizations/org-a/invitations",
            json={"email": "x@example.com", "role": "platform_admin"},
        )
        self.assertEqual(bad_role.status_code, 422)
        self.assertEqual(bad_role.json()["error"], "invalid_role")
        bad_teams = self.call(
            "POST", "/api/organizations/org-a/invitations",
            json={"email": "x@example.com", "role": "org_member", "initial_team_ids": ["tm-b"]},
        )
        self.assertEqual(bad_teams.status_code, 422)
        self.assertEqual(bad_teams.json()["error"], "invalid_initial_teams")
        missing_revoke = self.call(
            "POST", "/api/organizations/org-a/invitations/inv_missing/revoke"
        )
        self.assertEqual(missing_revoke.status_code, 404)
        self.assertEqual(missing_revoke.json()["error"], "invite_not_found")
        non_object = self.call(
            "POST", "/api/organizations/org-a/invitations",
            content=b"[]", headers={"content-type": "application/json"},
        )
        self.assertEqual(non_object.status_code, 422)
        self.assertEqual(non_object.json()["error"], "invalid_email")

    def test_end_to_end_org_team_invite_mail_accept_and_relations(self):
        self.configure_mail()
        self.session_ctx = self.ctx(self.org_admin_a)
        created = self.call(
            "POST", "/api/organizations/org-a/invitations",
            json={"email": "e2e@example.com", "role": "org_member", "initial_team_ids": ["tm-a"]},
        )
        self.assertEqual(created.status_code, 200, created.text)
        inv_id = created.json()["invitation"]["id"]
        mail_token = self.token_from_mail(inv_id)
        self.assertEqual(mail_token, created.json()["invite"]["token"])
        payload = mail.get_pending_payload(self.latest_delivery(inv_id)["id"])
        self.assertIn("https://admin.example.com/accept-invite#token=", payload.text_body)
        self.assertIn("组织 A", payload.text_body)
        accepted = self.accept(mail_token, TEST_PASSWORD, "E2E")
        self.assertEqual(accepted["provisioning"], "applied")
        listed = self.call("GET", "/api/organizations/org-a/invitations")
        item = next(entry for entry in listed.json()["invitations"] if entry["id"] == inv_id)
        self.assertEqual(item["status"], "accepted")
        self.assertEqual(item["delivery"]["status"], "pending")
        account = self.store.authenticate_password("e2e@example.com", TEST_PASSWORD)
        self.assertIsNotNone(account)
        # 团队邀请端到端
        self.session_ctx = self.ctx(self.team_admin_a)
        team_created = self.call(
            "POST", "/api/teams/tm-a/invitations",
            json={"email": "member@example.com", "role": "user"},
        )
        self.assertEqual(team_created.status_code, 200, team_created.text)
        team_inv_id = team_created.json()["invitation"]["id"]
        team_token = self.token_from_mail(team_inv_id)
        team_payload = mail.get_pending_payload(self.latest_delivery(team_inv_id)["id"])
        self.assertIn("团队 A", team_payload.text_body)
        team_result = self.accept(team_token)
        self.assertEqual(team_result["provisioning"], "applied")
        team_listed = self.call("GET", "/api/teams/tm-a/invitations")
        team_item = next(entry for entry in team_listed.json()["invitations"] if entry["id"] == team_inv_id)
        self.assertEqual(team_item["status"], "accepted")
        self.assertNotIn(team_token, team_listed.text)

    def test_accept_after_revoke_via_routes_rejected(self):
        self.session_ctx = self.ctx(self.platform_admin)
        created = self.call(
            "POST", "/api/teams/tm-a/invitations",
            json={"email": "revoke-e2e@example.com", "role": "user"},
        )
        inv_id = created.json()["invitation"]["id"]
        token = created.json()["invite"]["token"]
        revoked = self.call("POST", f"/api/teams/tm-a/invitations/{inv_id}/revoke")
        self.assertEqual(revoked.status_code, 200)
        with self.assert_error("invite_invalid", status=400):
            self.accept(token, TEST_PASSWORD)


if __name__ == "__main__":
    unittest.main()
