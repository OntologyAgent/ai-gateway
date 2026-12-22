"""WP04：SSO HTTP 路由、回调、绑定会话匹配与权限分类测试（无网络）。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.store import AuthStore, LoginRateLimiter
from server.onboarding import mail, sso_routes
from server.onboarding.identities import IdentityProviderRegistry, ProviderError, ProviderIdentity
from server.onboarding.store import OnboardingStore
from server.system import change_flow

TEST_PASSWORD = "StrongPassw0rd!2026"

KEYS_SCHEMA = """
CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, enabled INTEGER NOT NULL, name TEXT);
CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id));
CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT);
CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id));
CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT);
"""


def _make_keys_db(path: Path) -> None:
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


def _make_registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript("CREATE TABLE endpoints (id TEXT PRIMARY KEY, model_name TEXT NOT NULL); INSERT INTO endpoints VALUES ('ep-1','m-one');")
        conn.commit()
    finally:
        conn.close()


class FakeAdapter:
    provider_id = "dingtalk"
    display_name = "钉钉"
    icon = "dingtalk"

    def __init__(self):
        self.last_state = None
        self.last_nonce = None
        self.last_challenge = None
        self.identity = ProviderIdentity(
            provider="dingtalk", subject="sub-1", email="alice@example.com",
            email_verified=True, display_name="Alice",
        )
        self.error = None
        self.calls = []

    def authorization_url(self, *, state, redirect_uri, nonce=None, code_challenge=None):
        self.last_state = state
        self.last_nonce = nonce
        self.last_challenge = code_challenge
        self.calls.append(("authorize", state, redirect_uri))
        return f"https://provider.example/auth?state={state}&redirect_uri={redirect_uri}"

    async def exchange_callback(self, *, code, redirect_uri, expected_state, expected_nonce=None, code_verifier=None):
        self.calls.append(("exchange", code, expected_state, expected_nonce, code_verifier))
        if self.error is not None:
            raise self.error
        if expected_state != self.last_state:
            raise ProviderError("state_mismatch")
        return self.identity


class SsoRouteTests(unittest.IsolatedAsyncioTestCase):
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
        self.root_id = self._make_account("root", "platform_admin")
        self.member_id = self._make_account("member", "internal_member")
        self.adapter = FakeAdapter()
        self.registry = IdentityProviderRegistry()
        self.registry.register(self.adapter)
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
            mock.patch.object(main, "_SSO_REGISTRY", self.registry),
            mock.patch.object(change_flow, "_main", return_value=main),
            mock.patch.dict(os.environ, {
                "SSO_PUBLIC_BASE_URL": "https://admin.example.com",
                "ADMIN_MAIL_WORKER_DISABLED": "1",
            }, clear=False),
        ]
        for p in self.patches:
            p.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        )
        self.store.save_onboarding_policy({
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

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _make_account(self, login: str, role: str) -> str:
        account, invite = self.store.create_account(login, "internal", login.title(), created_by="bootstrap")
        self.store.accept_invite(invite["token"], TEST_PASSWORD)
        self.storage_perm().set_role(account["id"], role, updated_by="test")
        return account["id"]

    def storage_perm(self):
        return self.perm

    async def login(self, name: str, password: str = TEST_PASSWORD):
        return await self.client.post("/api/auth/login", json={"username": name, "password": password})

    async def anonymous(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    def raw_rows(self, sql: str, params: tuple = ()):
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    async def start_login(self, client: httpx.AsyncClient | None = None) -> str:
        target = client or self.client
        response = await target.get("/api/auth/sso/dingtalk/start")
        self.assertEqual(response.status_code, 200, response.text)
        return self.adapter.last_state

    async def test_providers_public_only_configured_metadata(self):
        response = await self.client.get("/api/auth/sso/providers")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "providers": [{"provider_id": "dingtalk", "display_name": "钉钉", "icon": "dingtalk"}],
        })
        self.assertNotIn("secret", response.text.lower())

    async def test_unknown_provider_start_and_callback(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as anon:
            r = await anon.get("/api/auth/sso/unknown/start")
            self.assertEqual(r.status_code, 404)
            self.assertEqual(r.json()["error"], "sso_provider_not_configured")
            r = await anon.get("/api/auth/sso/unknown/callback?code=x&state=y")
            self.assertEqual(r.status_code, 302)
            self.assertEqual(r.headers["location"], "/?sso_error=sso_provider_not_configured")

    async def test_start_uses_public_base_url_and_stores_only_state_hash(self):
        async with await self.anonymous() as anon:
            state = await self.start_login(anon)
        rows = self.raw_rows("SELECT * FROM admin_sso_transactions")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["redirect_uri"], "https://admin.example.com/api/auth/sso/dingtalk/callback")
        self.assertEqual(rows[0]["state_hash"], hashlib.sha256(state.encode()).hexdigest())
        self.assertNotIn(state, json.dumps(dict(rows[0])))
        self.assertNotEqual(rows[0]["state_hash"], state)
        self.assertTrue(self.adapter.last_nonce)
        self.assertTrue(self.adapter.last_challenge)

    async def test_public_base_url_falls_back_to_mail_settings(self):
        self.store.save_mail_settings({
            "enabled": False,
            "host": "", "port": 0, "security": "starttls",
            "from_address": "admin@example.com", "from_name": "AI Gateway",
            "public_base_url": "https://mail.example.com",
        }, actor="test")
        with mock.patch.dict(os.environ, {"SSO_PUBLIC_BASE_URL": ""}, clear=False):
            async with await self.anonymous() as anon:
                await self.start_login(anon)
        rows = self.raw_rows("SELECT redirect_uri FROM admin_sso_transactions")
        self.assertEqual(rows[0]["redirect_uri"], "https://mail.example.com/api/auth/sso/dingtalk/callback")

    async def test_public_base_url_missing_uses_stable_error(self):
        self.store.save_mail_settings({
            "enabled": False, "host": "", "port": 0, "security": "starttls",
            "from_address": "admin@example.com", "from_name": "AI Gateway",
            "public_base_url": "",
        }, actor="test")
        with mock.patch.dict(os.environ, {"SSO_PUBLIC_BASE_URL": ""}, clear=False):
            async with await self.anonymous() as anon:
                r = await anon.get("/api/auth/sso/dingtalk/start")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "sso_public_url_missing")

    async def test_callback_login_sets_cookie_and_redirects_home(self):
        async with await self.anonymous() as anon:
            state = await self.start_login(anon)
            r = await anon.get(f"/api/auth/sso/dingtalk/callback", params={"code": "auth-code-1", "state": state})
            self.assertEqual(r.status_code, 302)
            self.assertEqual(r.headers["location"], "/")
            self.assertIn("agw_session=", r.headers.get("set-cookie", ""))
            session = await anon.get("/api/auth/session")
            self.assertEqual(session.status_code, 200, session.text)
            account = session.json()["account"]
            self.assertEqual(account["email"], "alice@example.com")
            self.assertEqual(account["role"], "internal_member")

    async def test_callback_rejects_reused_and_unknown_state(self):
        async with await self.anonymous() as anon:
            state = await self.start_login(anon)
            first = await anon.get("/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state})
            self.assertEqual(first.status_code, 302)
            anon.cookies.clear()
            reused = await anon.get("/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state})
            self.assertEqual(reused.status_code, 302)
            self.assertEqual(reused.headers["location"], "/?sso_error=sso_transaction_invalid")
            unknown = await anon.get("/api/auth/sso/dingtalk/callback", params={"code": "c", "state": "nope"})
            self.assertEqual(unknown.headers["location"], "/?sso_error=sso_transaction_invalid")

    async def test_callback_provider_error_redacted(self):
        self.adapter.error = ProviderError("token_endpoint_secret_token_exchange_failed")
        async with await self.anonymous() as anon:
            state = await self.start_login(anon)
            r = await anon.get("/api/auth/sso/dingtalk/callback", params={"code": "secret-code", "state": state})
        self.assertEqual(r.headers["location"], "/?sso_error=sso_provider_error")
        self.assertNotIn("secret-code", r.headers["location"])
        self.assertNotIn("token_endpoint", r.headers["location"])

    async def test_bind_start_requires_session_and_callback_binds_current_account(self):
        async with await self.anonymous() as anon:
            r = await anon.post("/api/auth/sso/bind/dingtalk/start")
            self.assertEqual(r.status_code, 401)
        self.assertEqual((await self.login("root")).status_code, 200)
        r = await self.client.post("/api/auth/sso/bind/dingtalk/start")
        self.assertEqual(r.status_code, 200, r.text)
        state = self.adapter.last_state
        cb = await self.client.get("/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state})
        self.assertEqual(cb.status_code, 302)
        self.assertEqual(cb.headers["location"], "/security?sso_bind=ok")
        identities = await self.client.get("/api/auth/sso/identities")
        self.assertEqual(identities.status_code, 200)
        self.assertEqual([i["provider"] for i in identities.json()["identities"]], ["dingtalk"])
        self.assertEqual(identities.json()["identities"][0]["external_subject"], "sub-1")

    async def test_bind_callback_session_mismatch(self):
        self.assertEqual((await self.login("root")).status_code, 200)
        r = await self.client.post("/api/auth/sso/bind/dingtalk/start")
        self.assertEqual(r.status_code, 200)
        state = self.adapter.last_state
        async with await self.anonymous() as anon:
            cb = await anon.get("/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state})
        self.assertEqual(cb.status_code, 302)
        self.assertEqual(cb.headers["location"], "/security?sso_error=sso_bind_session_mismatch")
        self.assertEqual(self.raw_rows("SELECT COUNT(*) FROM admin_account_identities")[0][0], 0)

    async def test_self_unbind_and_keep_last_login_method(self):
        self.assertEqual((await self.login("root")).status_code, 200)
        r = await self.client.post("/api/auth/sso/bind/dingtalk/start")
        state = self.adapter.last_state
        self.assertEqual((await self.client.get("/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state})).status_code, 302)
        unbind = await self.client.delete("/api/auth/sso/identities/dingtalk")
        self.assertEqual(unbind.status_code, 200, unbind.text)
        self.assertTrue(unbind.json()["unbound"])
        again = await self.client.delete("/api/auth/sso/identities/dingtalk")
        self.assertEqual(again.status_code, 404)
        self.assertEqual(again.json()["error"], "identity_not_found")

    async def test_admin_identity_routes_permissions(self):
        self.assertEqual((await self.login("root")).status_code, 200)
        self.store.create_account_identity(
            "dingtalk", "sub-admin", self.root_id,
            email_at_provider="root@example.com", verified_at="2026-12-22T00:00:00Z",
        )
        r = await self.client.get(f"/api/auth/accounts/{self.root_id}/identities")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["identities"][0]["external_subject"], "sub-admin")
        r = await self.client.delete(f"/api/auth/accounts/{self.root_id}/identities/dingtalk")
        self.assertEqual(r.status_code, 200, r.text)

        await self.client.post("/api/auth/logout")
        self.assertEqual((await self.login("member")).status_code, 200)
        forbidden = await self.client.get(f"/api/auth/accounts/{self.root_id}/identities")
        self.assertEqual(forbidden.status_code, 403)
        forbidden_del = await self.client.delete(f"/api/auth/accounts/{self.root_id}/identities/dingtalk")
        self.assertEqual(forbidden_del.status_code, 403)

    async def test_route_classification(self):
        self.assertEqual(perm.classify_route("GET", "/api/auth/sso/providers"), ("public", None))
        self.assertEqual(perm.classify_route("GET", "/api/auth/sso/dingtalk/start"), ("public", None))
        self.assertEqual(perm.classify_route("GET", "/api/auth/sso/dingtalk/callback"), ("public", None))
        self.assertEqual(perm.classify_route("GET", "/api/auth/sso/identities"), ("self", None))
        self.assertEqual(perm.classify_route("POST", "/api/auth/sso/bind/dingtalk/start"), ("self", None))
        self.assertEqual(perm.classify_route("DELETE", "/api/auth/sso/identities/dingtalk"), ("self", None))
        self.assertEqual(perm.classify_route("GET", "/api/auth/accounts/u1/identities"), ("action", "account.read"))
        self.assertEqual(perm.classify_route("DELETE", "/api/auth/accounts/u1/identities/dingtalk"), ("action", "sso.write"))

    async def test_callback_does_not_accept_return_to(self):
        async with await self.anonymous() as anon:
            state = await self.start_login(anon)
            r = await anon.get("/api/auth/sso/dingtalk/callback", params={
                "code": "c", "state": state, "return_to": "https://evil.example/",
            })
            self.assertEqual(r.status_code, 302)
            self.assertEqual(r.headers["location"], "/")


if __name__ == "__main__":
    unittest.main()
