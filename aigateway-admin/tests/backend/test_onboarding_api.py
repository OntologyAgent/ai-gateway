"""WP06：后端接口集成测试（main.app 真路由、onboarding 聚合、reauth、账号邮箱/邀请与统一邀请接受）。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import httpx
from fastapi.routing import APIRoute

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.store import AuthStore, LoginRateLimiter, utc_iso
from server.onboarding import invitations, mail, registration
from server.onboarding.store import OnboardingStore
from server.system import change_flow
from tests.backend.confirm_fixture import confirm_headers

SECRET_ENV = "ADMIN_MAIL_SECRET_KEY"
TEST_SECRET_KEY = "test-mail-secret-key-0123456789abcdef"  # test-only
TEST_PASSWORD = "StrongPassw0rd!2026"
TEST_SMTP_PASSWORD = "smtp-auth-password-9f3c2b7a"
TEST_EMAIL = "alice@example.com"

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
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1,NULL);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _make_registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE endpoints (id TEXT PRIMARY KEY, model_name TEXT NOT NULL);
            INSERT INTO endpoints VALUES ('ep-1','m-one');
            INSERT INTO endpoints VALUES ('ep-2','m-two');
            """
        )
        conn.commit()
    finally:
        conn.close()


class FakeRunner:
    """测试用 admin apply：把规范化后的 ops 幂等写入临时身份库。"""

    def __init__(self, keys_db: str):
        self.keys_db = keys_db
        self.fail = False
        self.fail_after_write = False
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
                elif name == "team.upsert":
                    conn.execute("UPDATE teams SET models=? WHERE id=?", (json.dumps(op["models"]), op["id"]))
                elif name == "project.upsert":
                    conn.execute("UPDATE projects SET models=? WHERE id=?", (json.dumps(op["models"]), op["id"]))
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


class OnboardingApiTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin_db = str(root / "admin.db")
        self.keys_db = str(root / "keys.db")
        self.registry_db = str(root / "registry.db")
        AuthStore(self.admin_db).initialize()
        self.store = OnboardingStore(self.admin_db)
        _make_keys_db(Path(self.keys_db))
        _make_registry_db(Path(self.registry_db))
        self.perm = perm.PermissionStore(self.admin_db)
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], TEST_PASSWORD)
        self.root_id = account["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        self.runner = FakeRunner(self.keys_db)
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", self.admin_db),
            mock.patch.object(main, "KEYS_DB", self.keys_db),
            mock.patch.object(main, "REGISTRY_DB", self.registry_db),
            mock.patch.object(main, "USAGE_DB", str(root / "usage.db")),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(change_flow, "_main", return_value=main),
            mock.patch.object(change_flow, "_run_admin", new=self.runner),
            mock.patch.object(
                registration, "_REGISTRATION_LIMITER",
                LoginRateLimiter(window_seconds=900, limit=100, lock_seconds=900),
            ),
            mock.patch.dict(
                os.environ,
                {
                    SECRET_ENV: TEST_SECRET_KEY,
                    "ADMIN_MAIL_WORKER_DISABLED": "1",
                },
                clear=False,
            ),
        ]
        for patcher in self.patches:
            patcher.start()
        mail.clear_payloads()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        mail.clear_payloads()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    # ── helpers ──
    async def login(self, name: str = "root", password: str = TEST_PASSWORD) -> httpx.Response:
        return await self.client.post("/api/auth/login", json={"username": name, "password": password})

    async def reauth(self, action: str, target: str | None = None, password: str = TEST_PASSWORD) -> dict:
        body: dict = {"password": password, "purpose": "onboarding", "action": action}
        if target is not None:
            body["target"] = target
        response = await self.client.post("/api/auth/reauth", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return {"x-reauth-token": response.json()["reauth_token"]}

    async def anonymous(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    def configure_mail(self, *, enabled: bool = True, password: str | None = TEST_SMTP_PASSWORD) -> None:
        from server.onboarding import crypto

        data: dict = {
            "enabled": enabled,
            "host": "127.0.0.1",
            "port": 2525,
            "security": "none",
            "username": "smtp-user",
            "from_address": "admin@example.com",
            "from_name": "AI Gateway",
            "reply_to": "support@example.com",
            "public_base_url": "https://admin.example.com",
            "site_name": "AI Gateway",
            "support_email": "support@example.com",
        }
        if password:
            data["password_ciphertext"] = crypto.encrypt_secret(password)
        self.store.save_mail_settings(data, actor="test")

    def valid_policy(self, **overrides) -> dict:
        data = {
            "self_registration_enabled": True,
            "allowed_email_domains": ["Example.COM.", "example.com"],
            "default_account_kind": "internal",
            "default_role": "internal_member",
            "default_organization_id": "org-a",
            "default_org_role": "org_member",
            "default_team_id": "tm-a",
            "default_team_role": "user",
            "default_project_id": "p-a",
            "default_models": ["m-one", "m-two"],
        }
        data.update(overrides)
        return data

    def raw_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def raw_rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def keys_rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.keys_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def events(self, event: str | None = None) -> list[sqlite3.Row]:
        if event is None:
            return self.raw_rows("SELECT * FROM admin_auth_events ORDER BY rowid")
        return self.raw_rows(
            "SELECT * FROM admin_auth_events WHERE event=? ORDER BY rowid", (event,)
        )

    def request_token(self, email: str) -> str:
        rows = self.raw_rows(
            "SELECT id FROM admin_mail_deliveries WHERE related_kind='registration_request' "
            "AND recipient_email=? ORDER BY rowid DESC",
            (email,),
        )
        for row in rows:
            payload = mail.get_pending_payload(row["id"])
            if payload is None:
                continue
            match = re.search(r"/register/verify#token=([^\s\"'<]+)", payload.text_body)
            if match:
                return urllib.parse.unquote(match.group(1))
        raise AssertionError("测试邮件中没有找到注册验证令牌")


class RouteWiringAndMiddlewareTests(OnboardingApiTestBase):
    async def test_public_and_protected_onboarding_routes(self):
        response = await self.client.get("/api/auth/register/info")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["enabled"], False)

        unauth = await self.client.get("/api/onboarding/policy")
        self.assertEqual(unauth.status_code, 401)

        await self.login()
        matrix = await self.client.get("/api/auth/permissions")
        self.assertEqual(matrix.status_code, 200)
        self.assertEqual(len(matrix.json()["roles"]), 8)
        self.assertEqual(len(matrix.json()["actions"]), 35)

        # 内部只读角色（运维）可按 onboarding.read 读取入驻配置；写与重试仍要 onboarding.write
        ops, inv = self.store.create_account("ops.user", "internal", "Ops", created_by=self.root_id)
        self.store.accept_invite(inv["token"], TEST_PASSWORD)
        self.perm.set_role(ops["id"], "ops", updated_by="test")
        other = await self.anonymous()
        try:
            login = await other.post("/api/auth/login", json={"username": "ops.user", "password": TEST_PASSWORD})
            self.assertEqual(login.status_code, 200, login.text)
            readable = await other.get("/api/onboarding/policy")
            self.assertEqual(readable.status_code, 200, readable.text)
            denied_jobs = await other.post("/api/onboarding/jobs/job_x/retry")
            self.assertEqual(denied_jobs.status_code, 403)
        finally:
            await other.aclose()

    async def test_must_change_password_user_can_use_public_registration_paths(self):
        target, inv = self.store.create_account("reader", "internal", "Reader", created_by=self.root_id)
        self.store.accept_invite(inv["token"], TEST_PASSWORD)
        self.store.admin_reset_password(target["id"], TEST_PASSWORD)
        self.perm.set_role(target["id"], "internal_readonly", updated_by="test")
        client = await self.anonymous()
        try:
            login = await client.post("/api/auth/login", json={"username": "reader", "password": TEST_PASSWORD})
            self.assertEqual(login.status_code, 200, login.text)
            self.assertTrue(login.json()["account"]["must_change_password"])
            info = await client.get("/api/auth/register/info")
            self.assertEqual(info.status_code, 200, info.text)
            submit = await client.post("/api/auth/register", json={"email": "x@example.com"})
            self.assertEqual(submit.status_code, 200, submit.text)
            verify_info = await client.post("/api/auth/register/verify/info", json={"token": "nope"})
            self.assertEqual(verify_info.status_code, 200)
            blocked = await client.get("/api/onboarding/policy")
            self.assertEqual(blocked.status_code, 403)
            self.assertEqual(blocked.json()["error"], "must_change_password")
        finally:
            await client.aclose()

    def test_must_change_prefix_and_route_classification_cover_app(self):
        self.assertIn("/api/auth/register/", main._MUST_CHANGE_PUBLIC_PREFIXES)
        self.assertIn("/api/auth/invite/", main._MUST_CHANGE_PUBLIC_PREFIXES)

        def flatten(routes):
            out = []
            for route in routes:
                if type(route).__name__ == "_IncludedRouter":
                    original = getattr(route, "original_router", None)
                    out.extend(flatten(getattr(original, "routes", [])))
                else:
                    out.append(route)
            return out

        missing = []
        for route in flatten(main.app.routes):
            if not isinstance(route, APIRoute) or not str(route.path).startswith("/api/"):
                continue
            for method in sorted(route.methods or []):
                if method in ("HEAD", "OPTIONS"):
                    continue
                if perm.classify_route(method, route.path) is None:
                    missing.append((method, route.path))
        self.assertEqual(missing, [])


class OnboardingReauthTests(OnboardingApiTestBase):
    async def test_onboarding_reauth_issues_scoped_token_and_audits_without_password(self):
        await self.login()
        response = await self.client.post(
            "/api/auth/reauth",
            json={"password": TEST_PASSWORD, "purpose": "onboarding", "action": "mail.settings", "target": "1"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["reauth_token"])
        self.assertEqual(body["expires_in"], 300)
        row = self.raw_rows(
            "SELECT scope, context, consumed_at FROM admin_reauth_tokens WHERE token_hash=?",
            (__import__("hashlib").sha256(body["reauth_token"].encode()).hexdigest(),),
        )[0]
        self.assertEqual(row["scope"], "onboarding")
        self.assertEqual(row["context"], "mail.settings:1")
        self.assertIsNone(row["consumed_at"])
        events = self.events("reauth_success")
        self.assertTrue(events)
        self.assertNotIn(TEST_PASSWORD, json.dumps([dict(e) for e in events], ensure_ascii=False))

    async def test_onboarding_reauth_errors(self):
        await self.login()
        wrong = await self.client.post(
            "/api/auth/reauth",
            json={"password": "wrong-password", "purpose": "onboarding", "action": "mail.settings", "target": "1"},
        )
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        failed = self.events("reauth_failed")
        self.assertTrue(failed)
        self.assertNotIn("wrong-password", json.dumps([dict(e) for e in failed], ensure_ascii=False))

        unknown = await self.client.post(
            "/api/auth/reauth",
            json={"password": TEST_PASSWORD, "purpose": "onboarding", "action": "evil.action"},
        )
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(unknown.json()["error"], "invalid_reauth_action")

        missing = await self.client.post(
            "/api/auth/reauth", json={"password": TEST_PASSWORD, "purpose": "onboarding"}
        )
        self.assertEqual(missing.status_code, 400)

        no_session = await self.anonymous()
        try:
            unauth = await no_session.post(
                "/api/auth/reauth",
                json={"password": TEST_PASSWORD, "purpose": "onboarding", "action": "mail.settings"},
            )
            self.assertEqual(unauth.status_code, 401)
        finally:
            await no_session.aclose()

    async def test_legacy_change_plan_reauth_unchanged(self):
        await self.login()
        main._plans["plan-token"] = {
            "doc": {"ops": [{"op": "key.create"}]},
            "expires_at": time.time() + 60,
            "used": False,
        }
        ok = await self.client.post(
            "/api/auth/reauth", json={"password": TEST_PASSWORD, "change_token": "plan-token"}
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        row = self.raw_rows(
            "SELECT scope FROM admin_reauth_tokens WHERE token_hash=?",
            (__import__("hashlib").sha256(ok.json()["reauth_token"].encode()).hexdigest(),),
        )[0]
        self.assertEqual(row["scope"], main.REAUTH_SCOPE)

        main._plans["plan-plain"] = {
            "doc": {"ops": [{"op": "setting.upsert"}]},
            "expires_at": time.time() + 60,
            "used": False,
        }
        plain = await self.client.post(
            "/api/auth/reauth", json={"password": TEST_PASSWORD, "change_token": "plan-plain"}
        )
        self.assertEqual(plain.status_code, 422)
        self.assertEqual(plain.json()["error"], "reauth_not_required")
        old_params = await self.client.post("/api/auth/reauth", json={})
        self.assertEqual(old_params.status_code, 400)

    async def test_onboarding_token_is_single_use_bound_to_action_and_account(self):
        await self.login()
        headers = await self.reauth("onboarding.policy", "1")
        first = await self.client.put(
            "/api/onboarding/policy", json={"self_registration_enabled": False}, headers=headers
        )
        self.assertEqual(first.status_code, 200, first.text)
        reused = await self.client.put(
            "/api/onboarding/policy", json={"self_registration_enabled": False}, headers=headers
        )
        self.assertEqual(reused.status_code, 403)
        self.assertEqual(reused.json()["error"], "reauth_consumed")

        # 跨 action：token 绑定 mail.settings:1，不能用于 policy
        mail_headers = await self.reauth("mail.settings", "1")
        mismatch = await self.client.put(
            "/api/onboarding/policy", json={}, headers=mail_headers
        )
        self.assertEqual(mismatch.status_code, 403)
        self.assertEqual(mismatch.json()["error"], "reauth_scope_mismatch")

        # 过期
        expired_headers = await self.reauth("onboarding.policy", "1")
        self.raw_exec(
            "UPDATE admin_reauth_tokens SET expires_at = expires_at - 1000 WHERE consumed_at IS NULL"
        )
        expired = await self.client.put(
            "/api/onboarding/policy", json={}, headers=expired_headers
        )
        self.assertEqual(expired.status_code, 403)
        self.assertEqual(expired.json()["error"], "reauth_expired")

        # 跨账号：另一个平台超管的会话不能使用 root 的 token
        second, inv = self.store.create_account("root2", "internal", "Root 2", created_by=self.root_id)
        self.store.accept_invite(inv["token"], TEST_PASSWORD)
        self.perm.set_role(second["id"], "platform_admin", updated_by="test")
        cross_headers = await self.reauth("onboarding.policy", "1")
        other = await self.anonymous()
        try:
            login = await other.post("/api/auth/login", json={"username": "root2", "password": TEST_PASSWORD})
            self.assertEqual(login.status_code, 200, login.text)
            cross = await other.put(
                "/api/onboarding/policy", json={}, headers=cross_headers
            )
            self.assertEqual(cross.status_code, 403)
            self.assertEqual(cross.json()["error"], "reauth_invalid")
        finally:
            await other.aclose()

        missing = await self.client.put("/api/onboarding/policy", json={})
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "reauth_required")


class PolicyAndJobsApiTests(OnboardingApiTestBase):
    async def test_get_policy_validates_and_warns_without_leaking_on_disabled(self):
        await self.login()
        response = await self.client.get("/api/onboarding/policy")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["self_registration_enabled"])
        self.assertFalse(body["validation"]["valid"])
        self.assertIn("default_models", body["validation"]["fields"])
        self.assertEqual(body["public_domain_warnings"], [])

        self.store.save_onboarding_policy(
            self.valid_policy(allowed_email_domains=["gmail.com", "example.com"]), actor="t"
        )
        response = await self.client.get("/api/onboarding/policy")
        body = response.json()
        self.assertTrue(body["validation"]["valid"])
        self.assertEqual(body["validation"]["fields"], {})
        self.assertEqual(len(body["public_domain_warnings"]), 1)
        self.assertIn("gmail.com", body["public_domain_warnings"][0])

    async def test_put_policy_requires_reauth_validates_and_saves(self):
        await self.login()
        headers = await self.reauth("onboarding.policy", "1")
        payload = self.valid_policy(
            allowed_email_domains=["Example.COM. ", "example.com", "corp.example"]
        )
        saved = await self.client.put("/api/onboarding/policy", json=payload, headers=headers)
        self.assertEqual(saved.status_code, 200, saved.text)
        body = saved.json()
        self.assertTrue(body["self_registration_enabled"])
        self.assertEqual(body["allowed_email_domains"], ["example.com", "corp.example"])
        self.assertTrue(body["validation"]["valid"])
        self.assertEqual(body["updated_by"], self.root_id)
        stored = self.store.get_onboarding_policy()
        self.assertTrue(stored["self_registration_enabled"])

        events = self.events("onboarding_policy_updated")
        self.assertTrue(events)
        detail = json.loads(events[-1]["detail"])
        self.assertTrue(detail["self_registration_enabled"])
        self.assertEqual(detail["allowed_domain_count"], 2)

        # 无效策略：开启失败保持关闭，返回字段级错误
        off_headers = await self.reauth("onboarding.policy", "1")
        off = await self.client.put(
            "/api/onboarding/policy", json={"self_registration_enabled": False}, headers=off_headers
        )
        self.assertEqual(off.status_code, 200, off.text)
        self.assertFalse(self.store.get_onboarding_policy()["self_registration_enabled"])
        bad_headers = await self.reauth("onboarding.policy", "1")
        bad = await self.client.put(
            "/api/onboarding/policy",
            json={"self_registration_enabled": True, "allowed_email_domains": ["*.example.com"]},
            headers=bad_headers,
        )
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(bad.json()["error"], "invalid_onboarding_policy")
        self.assertIn("allowed_email_domains", bad.json()["fields"])
        self.assertFalse(self.store.get_onboarding_policy()["self_registration_enabled"])

        # 未二次认证
        denied = await self.client.put(
            "/api/onboarding/policy", json={"self_registration_enabled": False}
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"], "reauth_required")

    async def test_public_registration_verify_accept_end_to_end_through_app(self):
        self.configure_mail()
        saved = self.store.save_onboarding_policy(self.valid_policy(), actor="test")
        self.assertTrue(saved["self_registration_enabled"])
        client = await self.anonymous()
        try:
            submit = await client.post("/api/auth/register", json={"email": TEST_EMAIL})
            self.assertEqual(submit.status_code, 200, submit.text)
            self.assertTrue(submit.json()["ok"])
            token = self.request_token(TEST_EMAIL)
            self.assertNotIn(token, submit.text)
            info = await client.post("/api/auth/register/verify/info", json={"token": token})
            self.assertEqual(info.status_code, 200, info.text)
            self.assertEqual(info.json()["email"], TEST_EMAIL)
            accepted = await client.post(
                "/api/auth/register/verify/accept",
                json={"token": token, "password": TEST_PASSWORD, "display_name": "Alice"},
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(
                accepted.json(),
                {"activated": True, "login_name": TEST_EMAIL, "provisioning": "applied"},
            )
            replay = await client.post(
                "/api/auth/register/verify/accept",
                json={"token": token, "password": TEST_PASSWORD, "display_name": "Alice"},
            )
            self.assertEqual(replay.status_code, 400)
            self.assertEqual(replay.json()["error"], "registration_used")
        finally:
            await client.aclose()
        events = {row["event"] for row in self.events()}
        self.assertIn("registration_requested", events)
        self.assertIn("registration_completed", events)
        self.assertIn("onboarding_job_applied", events)

    async def test_job_retry_dispatches_registration_and_invitation_jobs(self):
        self.configure_mail()
        self.store.save_onboarding_policy(self.valid_policy(), actor="test")
        client = await self.anonymous()
        try:
            await client.post("/api/auth/register", json={"email": "retry-reg@example.com"})
            token = self.request_token("retry-reg@example.com")
            self.runner.fail = True
            accepted = await client.post(
                "/api/auth/register/verify/accept",
                json={"token": token, "password": TEST_PASSWORD, "display_name": "Retry"},
            )
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertEqual(accepted.json()["provisioning"], "failed")
            request_rows = self.raw_rows(
                "SELECT id FROM admin_registration_requests WHERE email='retry-reg@example.com'"
            )
            job = self.raw_rows(
                "SELECT id, source_kind FROM admin_onboarding_jobs WHERE source_kind='registration' AND source_id=?",
                (request_rows[0]["id"],),
            )[0]
            self.runner.fail = False
            await self.login()
            retried = await self.client.post(f"/api/onboarding/jobs/{job['id']}/retry")
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertTrue(retried.json()["ok"])
            self.assertEqual(retried.json()["provisioning"], "applied")
            again = await self.client.post(f"/api/onboarding/jobs/{job['id']}/retry")
            self.assertEqual(again.status_code, 200)
            self.assertEqual(again.json()["provisioning"], "applied")
            missing = await self.client.post("/api/onboarding/jobs/job_missing/retry")
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(missing.json()["error"], "onboarding_job_not_found")
        finally:
            await client.aclose()

    async def test_invitation_job_retry_uses_invitation_service_and_audits(self):
        await self.login()
        created = await self.client.post(
            "/api/organizations/org-a/invitations",
            json={"email": "retry-inv@example.com", "role": "org_member", "initial_team_ids": ["tm-a"]},
        )
        self.assertEqual(created.status_code, 200, created.text)
        invite_token = created.json()["invite"]["token"]
        self.runner.fail = True
        client = await self.anonymous()
        try:
            accepted = await client.post(
                "/api/auth/invite/accept",
                json={"token": invite_token, "password": TEST_PASSWORD, "display_name": "Inv Retry"},
            )
        finally:
            await client.aclose()
        self.assertEqual(accepted.status_code, 503, accepted.text)
        self.assertEqual(accepted.json()["error"], "provisioning_failed")
        self.assertTrue(accepted.json()["accepted"])
        job = self.raw_rows(
            "SELECT id FROM admin_onboarding_jobs WHERE source_kind='invitation'"
        )[0]
        self.runner.fail = False
        retried = await self.client.post(f"/api/onboarding/jobs/{job['id']}/retry")
        self.assertEqual(retried.status_code, 200, retried.text)
        body = retried.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["provisioning"], "applied")
        self.assertEqual(body["invitation_status"], "accepted")
        events = {row["event"] for row in self.events()}
        self.assertIn("invitation_job_retried", events)
        rows = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE organization_id='org-a' AND user_role='org_member'"
        )
        self.assertEqual(len(rows), 1)


class AccountEmailAndInvitationApiTests(OnboardingApiTestBase):
    async def test_update_account_email_requires_reauth_and_handles_conflicts(self):
        await self.login()
        target, inv = self.store.create_account("alice", "internal", "Alice", created_by=self.root_id)
        self.store.accept_invite(inv["token"], TEST_PASSWORD)
        other, other_inv = self.store.create_account("bob", "internal", "Bob", created_by=self.root_id)
        self.store.accept_invite(other_inv["token"], TEST_PASSWORD)
        self.store.set_account_email(other["id"], "taken@example.com")

        no_reauth = await self.client.put(
            f"/api/auth/accounts/{target['id']}/email", json={"email": "alice@example.com"}
        )
        self.assertEqual(no_reauth.status_code, 403)
        self.assertEqual(no_reauth.json()["error"], "reauth_required")

        wrong_target = await self.reauth("account.email", other["id"])
        mismatch = await self.client.put(
            f"/api/auth/accounts/{target['id']}/email",
            json={"email": "alice@example.com"},
            headers=wrong_target,
        )
        self.assertEqual(mismatch.status_code, 403)
        self.assertEqual(mismatch.json()["error"], "reauth_scope_mismatch")

        headers = await self.reauth("account.email", target["id"])
        ok = await self.client.put(
            f"/api/auth/accounts/{target['id']}/email",
            json={"email": "Alice@Example.COM"},
            headers=headers,
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        account = ok.json()["account"]
        self.assertEqual(account["email"], "alice@example.com")
        self.assertIsNone(account["email_verified_at"])

        headers = await self.reauth("account.email", target["id"])
        verified = await self.client.put(
            f"/api/auth/accounts/{target['id']}/email",
            json={"email": "alice@example.com", "verified": True},
            headers=headers,
        )
        self.assertEqual(verified.status_code, 200, verified.text)
        self.assertIsNotNone(verified.json()["account"]["email_verified_at"])

        headers = await self.reauth("account.email", target["id"])
        conflict = await self.client.put(
            f"/api/auth/accounts/{target['id']}/email",
            json={"email": "taken@example.com"},
            headers=headers,
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"], "email_conflict")

        headers = await self.reauth("account.email", target["id"])
        invalid = await self.client.put(
            f"/api/auth/accounts/{target['id']}/email",
            json={"email": "not-an-email"},
            headers=headers,
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error"], "invalid_email")

        events = self.events("account_email_updated")
        self.assertTrue(events)
        self.assertNotIn("alice@example.com", json.dumps([dict(e) for e in events], ensure_ascii=False))

    async def test_create_account_with_email_and_invite_mail_states(self):
        await self.login()
        # 邮件未启用：只返回人工链接
        dave_body = {"login_name": "dave", "email": "Dave@Example.COM", "display_name": "Dave", "role": "internal_readonly"}
        created = await self.client.post(
            "/api/auth/accounts",
            json=dave_body,
            headers=await confirm_headers(self.client, "account_create", "dave", dave_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        body = created.json()
        account = body["account"]
        self.assertEqual(account["email"], "dave@example.com")
        self.assertTrue(body["invite"]["token"])
        self.assertTrue(body["invite"]["link"].startswith("/accept-invite#token="))
        self.assertIsNone(body["delivery"])
        self.assertEqual(self.store.get_invitation(
            self.raw_rows("SELECT id FROM admin_invitations WHERE account_id=?", (account["id"],))[0]["id"]
        )["email"], "dave@example.com")

        # 邮件启用：入队 account_invite 并返回投递摘要
        self.configure_mail()
        invited = await self.client.post(
            f"/api/auth/accounts/{account['id']}/invite",
            headers=await confirm_headers(self.client, "account_invite", account["id"], {}),
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        invited_body = invited.json()
        self.assertTrue(invited_body["invite"]["token"])
        self.assertEqual(invited_body["delivery"]["status"], "pending")
        preview = mail.get_pending_payload(invited_body["delivery"]["id"])
        self.assertIsNotNone(preview)
        self.assertIn("/accept-invite#token=", preview.text_body)
        self.assertNotIn(invited_body["invite"]["token"], json.dumps({k: v for k, v in invited_body.items() if k != "invite"}))

        # 无邮箱账号不发送系统邮件
        plain_body = {"login_name": "plain", "display_name": "Plain", "kind": "external"}
        plain = await self.client.post(
            "/api/auth/accounts",
            json=plain_body,
            headers=await confirm_headers(self.client, "account_create", "plain", plain_body),
        )
        self.assertEqual(plain.status_code, 200, plain.text)
        self.assertIsNone(plain.json()["delivery"])
        reinvite = await self.client.post(
            f"/api/auth/accounts/{plain.json()['account']['id']}/invite",
            headers=await confirm_headers(self.client, "account_invite", plain.json()["account"]["id"], {}),
        )
        self.assertEqual(reinvite.status_code, 200, reinvite.text)
        self.assertIsNone(reinvite.json()["delivery"])

    async def test_account_invitation_list_revoke_and_failure_degrade(self):
        await self.login()
        erin_body = {"login_name": "erin@example.com", "email": "erin@example.com", "display_name": "Erin", "kind": "external"}
        created = await self.client.post(
            "/api/auth/accounts",
            json=erin_body,
            headers=await confirm_headers(self.client, "account_create", "erin@example.com", erin_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        account_id = created.json()["account"]["id"]
        token = created.json()["invite"]["token"]
        listed = await self.client.get(f"/api/auth/accounts/{account_id}/invitations")
        self.assertEqual(listed.status_code, 200, listed.text)
        items = listed.json()["invitations"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["target_type"], "account")
        self.assertEqual(items[0]["status"], "pending")
        self.assertNotIn(token, listed.text)
        self.assertNotIn("token_hash", listed.text)
        invitation_id = items[0]["id"]

        revoked = await self.client.post(
            f"/api/auth/accounts/{account_id}/invitations/{invitation_id}/revoke"
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()["invitation"]["status"], "revoked")
        again = await self.client.post(
            f"/api/auth/accounts/{account_id}/invitations/{invitation_id}/revoke"
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["invitation"]["status"], "revoked")
        info = await self.client.post("/api/auth/invite/info", json={"token": token})
        self.assertFalse(info.json()["valid"])
        missing = await self.client.post(f"/api/auth/accounts/{account_id}/invitations/inv_missing/revoke")
        self.assertEqual(missing.status_code, 404)

        # 旧链接已被撤销；新邀请接受后不可撤销
        reinvite = await self.client.post(
            f"/api/auth/accounts/{account_id}/invite",
            headers=await confirm_headers(self.client, "account_invite", account_id, {}),
        )
        self.assertEqual(reinvite.status_code, 200, reinvite.text)
        new_token = reinvite.json()["invite"]["token"]
        client = await self.anonymous()
        try:
            accept = await client.post(
                "/api/auth/invite/accept", json={"token": new_token, "password": TEST_PASSWORD}
            )
            self.assertEqual(accept.status_code, 200, accept.text)
        finally:
            await client.aclose()
        items = (await self.client.get(f"/api/auth/accounts/{account_id}/invitations")).json()["invitations"]
        consumed = next(item for item in items if item["status"] == "accepted")
        conflict = await self.client.post(
            f"/api/auth/accounts/{account_id}/invitations/{consumed['id']}/revoke"
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"], "invite_state_conflict")
        events = {row["event"] for row in self.events()}
        self.assertIn("invitation_revoked", events)

        # 邮件入队异常不能丢邀请
        self.configure_mail()
        reinvite2 = await self.client.post(
            f"/api/auth/accounts/{account_id}/invite",
            headers=await confirm_headers(self.client, "account_invite", account_id, {}),
        )
        self.assertEqual(reinvite2.status_code, 409)
        self.assertEqual(reinvite2.json()["error"], "account_active")
        pending_account, inv = self.store.create_account("frank", "internal", "Frank", created_by=self.root_id)
        self.store.set_account_email(pending_account["id"], "frank@example.com")
        invite_headers = await confirm_headers(self.client, "account_invite", pending_account["id"], {})
        with mock.patch.object(mail, "enqueue_system_mail", side_effect=RuntimeError("smtp secret boom")):
            failed_mail = await self.client.post(
                f"/api/auth/accounts/{pending_account['id']}/invite",
                headers=invite_headers,
            )
        self.assertEqual(failed_mail.status_code, 200, failed_mail.text)
        self.assertTrue(failed_mail.json()["invite"]["token"])
        self.assertIsNone(failed_mail.json()["delivery"])


class UnifiedInviteApiTests(OnboardingApiTestBase):
    async def test_legacy_account_invite_info_and_accept_semantics_preserved(self):
        await self.login()
        legacy_body = {"login_name": "legacy", "display_name": "Legacy", "role": "internal_readonly"}
        created = await self.client.post(
            "/api/auth/accounts",
            json=legacy_body,
            headers=await confirm_headers(self.client, "account_create", "legacy", legacy_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        token = created.json()["invite"]["token"]
        client = await self.anonymous()
        try:
            info = await client.post("/api/auth/invite/info", json={"token": token})
            self.assertEqual(info.status_code, 200, info.text)
            body = info.json()
            self.assertTrue(body["valid"])
            self.assertEqual(body["target_type"], "account")
            self.assertEqual(body["login_name"], "legacy")
            self.assertEqual(body["display_name"], "Legacy")
            self.assertTrue(body["requires_password"])
            self.assertNotIn(token, info.text)

            weak = await client.post(
                "/api/auth/invite/accept", json={"token": token, "password": "short"}
            )
            self.assertEqual(weak.status_code, 400)
            accepted = await client.post(
                "/api/auth/invite/accept", json={"token": token, "password": TEST_PASSWORD}
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json(), {"activated": True, "login_name": "legacy"})
            reused = await client.post(
                "/api/auth/invite/accept", json={"token": token, "password": TEST_PASSWORD}
            )
            self.assertEqual(reused.status_code, 400)
            self.assertEqual(reused.json()["error"], "invite_used")

            invalid = await client.post("/api/auth/invite/info", json={"token": "nope"})
            self.assertEqual(invalid.json(), {"valid": False, "reason": "invalid"})

            # 过期
            second_body = {"login_name": "legacy2", "display_name": "Legacy 2"}
            second = await self.client.post(
                "/api/auth/accounts",
                json=second_body,
                headers=await confirm_headers(self.client, "account_create", "legacy2", second_body),
            )
            self.assertEqual(second.status_code, 200, second.text)
            token2 = second.json()["invite"]["token"]
            self.raw_exec(
                "UPDATE admin_invitations SET expires_at=? WHERE account_id=?",
                (int(time.time()) - 10, second.json()["account"]["id"]),
            )
            expired = await client.post("/api/auth/invite/info", json={"token": token2})
            self.assertEqual(expired.json(), {"valid": False, "reason": "expired"})
            expired_accept = await client.post(
                "/api/auth/invite/accept", json={"token": token2, "password": TEST_PASSWORD}
            )
            self.assertEqual(expired_accept.status_code, 400)
        finally:
            await client.aclose()
        events = {row["event"] for row in self.events()}
        self.assertIn("invite_issued", events)
        self.assertIn("invite_accepted", events)

    async def test_org_invite_info_new_account_accept_and_concurrency(self):
        await self.login()
        created = await self.client.post(
            "/api/organizations/org-a/invitations",
            json={"email": "New.Join@Example.COM", "role": "org_member", "initial_team_ids": ["tm-a"]},
        )
        self.assertEqual(created.status_code, 200, created.text)
        body = created.json()
        self.assertIsNone(body["delivery"])
        token = body["invite"]["token"]
        inv_id = body["invitation"]["id"]
        self.assertEqual(body["invitation"]["email"], "new.join@example.com")

        client = await self.anonymous()
        try:
            info = await client.post("/api/auth/invite/info", json={"token": token})
            self.assertEqual(info.status_code, 200, info.text)
            data = info.json()
            self.assertTrue(data["valid"])
            self.assertEqual(data["target_type"], "organization")
            self.assertEqual(data["organization_id"], "org-a")
            self.assertEqual(data["organization_name"], "组织 A")
            self.assertEqual(data["role"], "org_member")
            self.assertEqual(data["initial_teams"], [{"id": "tm-a", "name": "团队 A"}])
            self.assertTrue(data["requires_password"])
            self.assertNotIn("login_name", data)
            self.assertNotIn(token, info.text)

            missing_password = await client.post("/api/auth/invite/accept", json={"token": token})
            self.assertEqual(missing_password.status_code, 400)
            self.assertEqual(missing_password.json()["error"], "password_policy")

            results = [
                await client.post(
                    "/api/auth/invite/accept",
                    json={"token": token, "password": TEST_PASSWORD, "display_name": "New Join"},
                ),
                await client.post(
                    "/api/auth/invite/accept",
                    json={"token": token, "password": TEST_PASSWORD, "display_name": "New Join"},
                ),
            ]
            # 首接受已完成后重开同一链接：applied 幂等返回同一成功结果
            self.assertEqual([r.status_code for r in results], [200, 200], [r.text for r in results])
            ok = results[0].json()
            self.assertEqual(results[1].json(), ok)
            self.assertEqual(
                ok,
                {
                    "accepted": True,
                    "created_account": True,
                    "login_name": "new.join@example.com",
                    "provisioning": "applied",
                },
            )
            self.assertIn("agw_session=", results[0].headers.get("set-cookie", ""))
            used = await client.post("/api/auth/invite/info", json={"token": token})
            self.assertEqual(used.json(), {"valid": False, "reason": "used"})
        finally:
            await client.aclose()
        account = self.store.find_account_by_email("new.join@example.com")
        self.assertIsNotNone(account)
        self.assertEqual(account["kind"], "external")
        self.assertIsNotNone(account["email_verified_at"])
        self.assertEqual(len(self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (account["id"],),
        )), 1)
        self.assertEqual(len(self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id='tm-a'",
            (account["id"],),
        )), 1)
        self.assertEqual(self.store.get_invitation(inv_id)["status"], "accepted")
        events = {row["event"] for row in self.events()}
        self.assertIn("invitation_created", events)
        self.assertIn("invitation_accepted", events)

    async def test_org_invite_for_existing_account_accepts_without_password(self):
        await self.login()
        existing, invite = self.store.create_account(
            "member@example.com", "external", "Member", created_by=self.root_id
        )
        self.store.accept_invite(invite["token"], TEST_PASSWORD)
        self.store.set_account_email(existing["id"], "member@example.com")
        created = await self.client.post(
            "/api/organizations/org-a/invitations",
            json={"email": "MEMBER@example.com", "role": "org_member"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        token = created.json()["invite"]["token"]
        client = await self.anonymous()
        try:
            info = await client.post("/api/auth/invite/info", json={"token": token})
            self.assertEqual(info.status_code, 200, info.text)
            self.assertFalse(info.json()["requires_password"])
            self.assertNotIn("login_name", info.json())
            self.assertNotIn("display_name", info.json())
            accepted = await client.post("/api/auth/invite/accept", json={"token": token})
            self.assertEqual(accepted.status_code, 200, accepted.text)
            body = accepted.json()
            self.assertEqual(body["accepted"], True)
            self.assertEqual(body["created_account"], False)
            self.assertEqual(body["login_name"], "member@example.com")
            self.assertEqual(body["provisioning"], "applied")
        finally:
            await client.aclose()
        # 密码未被重置
        self.assertIsNotNone(self.store.authenticate_password("member@example.com", TEST_PASSWORD))
        self.assertEqual(len(self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id='org-a'",
            (existing["id"],),
        )), 1)

    async def test_invite_accept_provisioning_failure_and_retry(self):
        await self.login()
        created = await self.client.post(
            "/api/organizations/org-a/invitations",
            json={"email": "fail@example.com", "role": "org_member"},
        )
        token = created.json()["invite"]["token"]
        self.runner.fail = True
        client = await self.anonymous()
        try:
            failed = await client.post(
                "/api/auth/invite/accept",
                json={"token": token, "password": TEST_PASSWORD, "display_name": "Fail"},
            )
            self.assertEqual(failed.status_code, 503, failed.text)
            body = failed.json()
            self.assertEqual(body["error"], "provisioning_failed")
            self.assertTrue(body["accepted"])
            self.assertNotIn(token, failed.text)
            still_failed = await client.post(
                "/api/auth/invite/accept",
                json={"token": token, "password": TEST_PASSWORD, "display_name": "Fail"},
            )
            self.assertEqual(still_failed.status_code, 503, still_failed.text)
            self.assertEqual(still_failed.json()["error"], "provisioning_failed")
            self.runner.fail = False
            recovered = await client.post(
                "/api/auth/invite/accept",
                json={"token": token, "password": TEST_PASSWORD, "display_name": "Fail"},
            )
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.json()["provisioning"], "applied")
            self.assertTrue(recovered.json()["created_account"])
        finally:
            await client.aclose()
        self.assertIsNotNone(self.store.find_account_by_email("fail@example.com"))
        job = self.raw_rows("SELECT id FROM admin_onboarding_jobs WHERE source_kind='invitation'")[0]
        self.runner.fail = False
        retried = await self.client.post(f"/api/onboarding/jobs/{job['id']}/retry")
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertTrue(retried.json()["ok"])
        self.assertEqual(retried.json()["provisioning"], "applied")


class AuditAndNoLeakTests(OnboardingApiTestBase):
    async def test_key_flows_write_redacted_audit_and_leave_no_secrets(self):
        log_records: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                log_records.append(self.format(record))

        handler = Capture()
        logging.getLogger().addHandler(handler)
        responses: list[str] = []
        try:
            await self.login()
            mail_headers = await self.reauth("mail.settings", "1")
            mail_resp = await self.client.put(
                "/api/onboarding/mail",
                json={
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": 2525,
                    "security": "none",
                    "username": "smtp-user",
                    "password": TEST_SMTP_PASSWORD,
                    "from_address": "admin@example.com",
                    "from_name": "AI Gateway",
                    "reply_to": "support@example.com",
                    "public_base_url": "https://admin.example.com",
                    "site_name": "AI Gateway",
                    "support_email": "support@example.com",
                },
                headers=mail_headers,
            )
            self.assertEqual(mail_resp.status_code, 200, mail_resp.text)
            responses.append(mail_resp.text)
            self.assertNotIn(TEST_SMTP_PASSWORD, mail_resp.text)

            policy_headers = await self.reauth("onboarding.policy", "1")
            policy_resp = await self.client.put(
                "/api/onboarding/policy", json=self.valid_policy(), headers=policy_headers
            )
            self.assertEqual(policy_resp.status_code, 200, policy_resp.text)
            responses.append(policy_resp.text)

            client = await self.anonymous()
            try:
                submit = await client.post("/api/auth/register", json={"email": TEST_EMAIL})
                self.assertEqual(submit.status_code, 200)
                responses.append(submit.text)
                reg_token = self.request_token(TEST_EMAIL)
                info = await client.post("/api/auth/register/verify/info", json={"token": reg_token})
                responses.append(info.text)
                accepted = await client.post(
                    "/api/auth/register/verify/accept",
                    json={"token": reg_token, "password": TEST_PASSWORD, "display_name": "Alice"},
                )
                self.assertEqual(accepted.status_code, 200, accepted.text)
                responses.append(accepted.text)
                self.assertNotIn(reg_token, accepted.text)
            finally:
                await client.aclose()

            created = await self.client.post(
                "/api/organizations/org-a/invitations",
                json={"email": "invitee@example.com", "role": "org_member", "initial_team_ids": ["tm-a"]},
            )
            self.assertEqual(created.status_code, 200, created.text)
            invite_token = created.json()["invite"]["token"]
            # 创建响应按契约一次性返回人工复制链接；令牌不得出现在后续响应/存储/日志
            self.assertIn(invite_token, created.json()["invite"]["link"])
            self.assertEqual(created.json()["delivery"]["status"], "pending")
            client = await self.anonymous()
            try:
                accepted_invite = await client.post(
                    "/api/auth/invite/accept",
                    json={"token": invite_token, "password": TEST_PASSWORD, "display_name": "Invitee"},
                )
                self.assertEqual(accepted_invite.status_code, 200, accepted_invite.text)
                responses.append(accepted_invite.text)
            finally:
                await client.aclose()

            target, inv = self.store.create_account("erin", "internal", "Erin", created_by=self.root_id)
            self.store.accept_invite(inv["token"], TEST_PASSWORD)
            email_headers = await self.reauth("account.email", target["id"])
            updated = await self.client.put(
                f"/api/auth/accounts/{target['id']}/email",
                json={"email": "erin@example.com"},
                headers=email_headers,
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            responses.append(updated.text)
            responses.append(updated.text)
        finally:
            logging.getLogger().removeHandler(handler)

        # 审计事件存在且含 actor/target/result
        expected_events = {
            "reauth_success", "mail_settings_updated", "onboarding_policy_updated",
            "registration_requested", "registration_completed", "invitation_created",
            "invitation_accepted", "account_email_updated",
        }
        rows = self.events()
        present = {row["event"] for row in rows}
        for event in expected_events:
            self.assertIn(event, present)
        for row in rows:
            if row["event"] in expected_events:
                self.assertIn(row["result"], ("success", "failed", "rejected", "ignored"))

        # 审计 detail 不含任何敏感值
        audit_blob = json.dumps([dict(row) for row in rows], ensure_ascii=False)
        # DB 文件（含审计/投递/任务/模板/账号）不含明文密码/令牌/授权码
        admin_bytes = Path(self.admin_db).read_bytes()
        keys_bytes = Path(self.keys_db).read_bytes()
        log_blob = "\n".join(log_records)
        response_blob = "\n".join(responses)
        for secret in (TEST_PASSWORD, reg_token, invite_token, TEST_SMTP_PASSWORD, inv["token"]):
            self.assertNotIn(secret, audit_blob)
            self.assertNotIn(secret.encode("utf-8"), admin_bytes)
            self.assertNotIn(secret.encode("utf-8"), keys_bytes)
            self.assertNotIn(secret, log_blob)
            self.assertNotIn(secret, response_blob)

        # 审计 detail 只保留稳定错误码/元数据
        self.assertTrue(all(
            row["event"] != "reauth_success" or row["detail"] is None
            or TEST_PASSWORD not in row["detail"]
            for row in rows
        ))


class MailWorkerLifecycleTests(unittest.TestCase):
    def test_startup_respects_disable_flag(self):
        async def run():
            async with main.app.router.lifespan_context(main.app):
                pass

        with mock.patch.dict(
            os.environ,
            {"ADMIN_MAIL_WORKER_DISABLED": "1", "ONBOARDING_RETRY_WORKER_DISABLED": "1"},
            clear=False,
        ):
            with mock.patch.object(main.onboarding_mail, "start_worker") as start, \
                    mock.patch.object(main.onboarding_mail, "stop_worker") as stop:
                asyncio.run(run())
                start.assert_not_called()
                stop.assert_called_once()

    def test_startup_starts_and_shutdown_stops_worker_even_if_start_fails(self):
        async def run():
            async with main.app.router.lifespan_context(main.app):
                pass

        env = {"ADMIN_MAIL_WORKER_DISABLED": "0", "ONBOARDING_RETRY_WORKER_DISABLED": "1"}
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(main.onboarding_mail, "start_worker", return_value=True) as start, \
                    mock.patch.object(main.onboarding_mail, "stop_worker") as stop:
                asyncio.run(run())
                start.assert_called_once()
                stop.assert_called_once()

            with mock.patch.object(
                main.onboarding_mail, "start_worker", side_effect=RuntimeError("boom")
            ) as start, mock.patch.object(main.onboarding_mail, "stop_worker") as stop:
                asyncio.run(run())
                start.assert_called_once()
                stop.assert_called_once()
                self.assertTrue(main.onboarding_mail.worker_running() is False)


if __name__ == "__main__":
    unittest.main()
