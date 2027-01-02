"""WP04：SSO HTTP 路由、回调、绑定会话匹配与权限分类测试（无网络）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.store import AuthStore, LoginRateLimiter
from server.onboarding import mail, sso_routes
from server.onboarding.identities import IdentityProviderRegistry, ProviderError, ProviderIdentity
from server.onboarding.sso import _AUDIT_DETAIL_WHITELIST
from server.onboarding.store import OnboardingStore
from server.system import change_flow

TEST_PASSWORD = "StrongPassw0rd!2026"
TEST_MAIL_SECRET = "test-mail-secret-key-0123456789abcdef"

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
            mock.patch.object(
                sso_routes,
                "_SSO_START_LIMITER",
                LoginRateLimiter(window_seconds=60, limit=20, lock_seconds=300),
            ),
            mock.patch.object(change_flow, "_main", return_value=main),
            mock.patch.object(
                sso_routes,
                "_SSO_EMAIL_LIMITER",
                LoginRateLimiter(window_seconds=600, limit=20, lock_seconds=300),
            ),
            mock.patch.dict(os.environ, {
                "SSO_PUBLIC_BASE_URL": "https://admin.example.com",
                "ADMIN_MAIL_WORKER_DISABLED": "1",
                "ADMIN_MAIL_SECRET_KEY": TEST_MAIL_SECRET,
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

    async def start_email_pending(
        self, client: httpx.AsyncClient, identity: ProviderIdentity | None = None,
    ) -> httpx.Response:
        self.adapter.identity = identity or ProviderIdentity(
            provider="dingtalk", subject="sub-email", email=None,
            email_verified=False, display_name="Email Pending",
        )
        state = await self.start_login(client)
        response = await client.get(
            "/api/auth/sso/dingtalk/callback", params={"code": "auth-code", "state": state},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/sso/email")
        return response

    def email_token(self, request_id: str) -> str:
        deliveries = self.raw_rows(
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
                return urllib.parse.unquote(match.group(1))
        raise AssertionError("测试邮件中没有找到 SSO 邮箱验证令牌")

    def email_request(self) -> sqlite3.Row:
        row = self.raw_rows(
            "SELECT * FROM admin_sso_email_requests ORDER BY rowid DESC LIMIT 1"
        )
        self.assertTrue(row)
        return row[0]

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
        self.assertEqual(perm.classify_route("POST", "/api/auth/sso/email/info"), ("public", None))
        self.assertEqual(perm.classify_route("POST", "/api/auth/sso/email/start"), ("public", None))
        self.assertEqual(perm.classify_route("POST", "/api/auth/sso/email/verify"), ("public", None))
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


    # ── M17.17 CSRF Cookie、清理与限流 ────────────────────────────────
    async def test_login_start_sets_http_only_csrf_cookie_without_state(self):
        async with await self.anonymous() as anon:
            response = await anon.get("/api/auth/sso/dingtalk/start")
        self.assertEqual(response.status_code, 200, response.text)
        state = self.adapter.last_state
        cookie_value = response.cookies.get(sso_routes.SSO_CSRF_COOKIE)
        self.assertTrue(cookie_value)
        self.assertEqual(
            cookie_value,
            hashlib.sha256(("sso-csrf:" + state).encode("utf-8")).hexdigest(),
        )
        self.assertNotEqual(cookie_value, state)
        self.assertNotIn(state, cookie_value)
        headers = "; ".join(response.headers.get_list("set-cookie"))
        self.assertIn("HttpOnly", headers)
        self.assertIn("Path=/api/auth/sso", headers)
        self.assertIn("SameSite=lax", headers)
        self.assertNotIn("Secure", headers)
        body = response.json()
        self.assertEqual(set(body), {"authorization_url", "expires_at"})
        self.assertNotIn("csrf_binding", body)

    async def test_login_start_cookie_marks_secure_for_https_or_config(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="https://admin.example.com",
        ) as https_client:
            https_resp = await https_client.get("/api/auth/sso/dingtalk/start")
            self.assertEqual(https_resp.status_code, 200, https_resp.text)
        https_headers = "; ".join(https_resp.headers.get_list("set-cookie"))
        self.assertIn("Secure", https_headers)
        with mock.patch.object(main, "COOKIE_SECURE", True):
            async with await self.anonymous() as anon:
                secure_resp = await anon.get("/api/auth/sso/dingtalk/start")
                self.assertEqual(secure_resp.status_code, 200, secure_resp.text)
        secure_headers = "; ".join(secure_resp.headers.get_list("set-cookie"))
        self.assertIn("Secure", secure_headers)

    async def test_login_callback_missing_csrf_cookie_rejected_and_audited(self):
        code_secret = "auth-code-secret-value"
        async with await self.anonymous() as starter, await self.anonymous() as attacker:
            start = await starter.get("/api/auth/sso/dingtalk/start")
            self.assertEqual(start.status_code, 200, start.text)
            self.assertIn(sso_routes.SSO_CSRF_COOKIE, starter.cookies)
            state = self.adapter.last_state
            cb = await attacker.get(
                "/api/auth/sso/dingtalk/callback",
                params={"code": code_secret, "state": state},
            )
            self.assertEqual(cb.status_code, 302)
            self.assertEqual(cb.headers["location"], "/?sso_error=sso_csrf_missing")
            clear_header = "; ".join(cb.headers.get_list("set-cookie"))
            self.assertIn(sso_routes.SSO_CSRF_COOKIE + "=", clear_header)
            self.assertIn("Max-Age=0", clear_header)
            self.assertFalse(any(call[0] == "exchange" for call in self.adapter.calls))
            # 事务已被作废：即使原浏览器带着 Cookie 也不能再使用。
            retry = await starter.get(
                "/api/auth/sso/dingtalk/callback",
                params={"code": code_secret, "state": state},
            )
            self.assertEqual(retry.headers["location"], "/?sso_error=sso_transaction_invalid")
            self.assertFalse(any(call[0] == "exchange" for call in self.adapter.calls))
            session = await attacker.get("/api/auth/session")
            self.assertEqual(session.status_code, 401)
        rows = self.raw_rows(
            "SELECT event, method, result, detail FROM admin_auth_events WHERE event='sso_login_denied'"
        )
        self.assertTrue(rows)
        event = rows[0]
        self.assertEqual(event["method"], "sso")
        self.assertEqual(event["result"], "denied")
        detail = json.loads(event["detail"])
        self.assertEqual(detail, {"provider": "dingtalk", "reason": "sso_csrf_missing"})
        self.assertTrue(set(detail) <= _AUDIT_DETAIL_WHITELIST)
        rendered = json.dumps(dict(event), ensure_ascii=False)
        self.assertNotIn(state, rendered)
        self.assertNotIn(code_secret, rendered)

    async def test_login_callback_tampered_csrf_cookie_rejected(self):
        code_secret = "auth-code-secret-value"
        async with await self.anonymous() as starter:
            start = await starter.get("/api/auth/sso/dingtalk/start")
            self.assertEqual(start.status_code, 200, start.text)
            state = self.adapter.last_state
            value = start.cookies.get(sso_routes.SSO_CSRF_COOKIE)
            tampered = value[:-1] + ("0" if value[-1] != "0" else "1")
        async with await self.anonymous() as attacker:
            cb = await attacker.get(
                "/api/auth/sso/dingtalk/callback",
                params={"code": code_secret, "state": state},
                headers={"cookie": f"{sso_routes.SSO_CSRF_COOKIE}={tampered}"},
            )
        self.assertEqual(cb.status_code, 302)
        self.assertEqual(cb.headers["location"], "/?sso_error=sso_csrf_mismatch")
        self.assertFalse(any(call[0] == "exchange" for call in self.adapter.calls))
        rows = self.raw_rows(
            "SELECT detail FROM admin_auth_events WHERE event='sso_login_denied'"
        )
        detail = json.loads(rows[0]["detail"])
        self.assertEqual(detail, {"provider": "dingtalk", "reason": "sso_csrf_mismatch"})
        rendered = json.dumps([dict(row) for row in rows], ensure_ascii=False)
        self.assertNotIn(state, rendered)
        self.assertNotIn(code_secret, rendered)

    async def test_login_callback_success_clears_csrf_cookie_and_sets_sso_session(self):
        async with await self.anonymous() as anon:
            start = await anon.get("/api/auth/sso/dingtalk/start")
            self.assertEqual(start.status_code, 200, start.text)
            self.assertIn(sso_routes.SSO_CSRF_COOKIE, anon.cookies)
            state = self.adapter.last_state
            r = await anon.get(
                "/api/auth/sso/dingtalk/callback", params={"code": "auth-code-1", "state": state},
            )
            self.assertEqual(r.status_code, 302)
            self.assertEqual(r.headers["location"], "/")
            set_cookie = "; ".join(r.headers.get_list("set-cookie"))
            self.assertIn("agw_session=", set_cookie)
            self.assertIn("Max-Age=0", set_cookie)
            self.assertNotIn(sso_routes.SSO_CSRF_COOKIE, anon.cookies)
            session = await anon.get("/api/auth/session")
            self.assertEqual(session.status_code, 200, session.text)
            self.assertEqual(session.json()["via"], "sso")

    async def test_login_callback_failure_clears_csrf_cookie(self):
        self.adapter.error = ProviderError("provider_exchange_failed")
        code_secret = "auth-code-secret-value"
        async with await self.anonymous() as anon:
            start = await anon.get("/api/auth/sso/dingtalk/start")
            self.assertEqual(start.status_code, 200, start.text)
            state = self.adapter.last_state
            r = await anon.get(
                "/api/auth/sso/dingtalk/callback",
                params={"code": code_secret, "state": state},
            )
            self.assertEqual(r.status_code, 302)
            self.assertEqual(r.headers["location"], "/?sso_error=sso_provider_error")
            set_cookie = "; ".join(r.headers.get_list("set-cookie"))
            self.assertIn("Max-Age=0", set_cookie)
            self.assertNotIn(sso_routes.SSO_CSRF_COOKIE, anon.cookies)
        rows = self.raw_rows("SELECT detail FROM admin_auth_events WHERE event='sso_provider_error'")
        detail = json.loads(rows[0]["detail"])
        self.assertTrue(set(detail) <= _AUDIT_DETAIL_WHITELIST)
        self.assertEqual(detail["provider"], "dingtalk")
        self.assertEqual(detail["code"], "provider_exchange_failed")
        rendered = json.dumps([dict(row) for row in rows], ensure_ascii=False)
        self.assertNotIn(state, rendered)
        self.assertNotIn(code_secret, rendered)
        self.assertNotIn("access_token", rendered)

    async def test_start_rate_limit_returns_429_with_retry_after(self):
        limiter = LoginRateLimiter(window_seconds=60, limit=2, lock_seconds=300)
        with mock.patch.object(sso_routes, "_SSO_START_LIMITER", limiter):
            async with await self.anonymous() as anon:
                first = await anon.get("/api/auth/sso/dingtalk/start")
                second = await anon.get("/api/auth/sso/dingtalk/start")
                third = await anon.get("/api/auth/sso/dingtalk/start")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(third.status_code, 429, third.text)
        body = third.json()
        self.assertEqual(body["error"], "too_many_attempts")
        self.assertGreater(body["retry_after"], 0)
        self.assertEqual(third.headers.get("retry-after"), str(body["retry_after"]))
        self.assertEqual(len(self.raw_rows("SELECT id FROM admin_sso_transactions")), 2)

    async def test_bind_start_shares_rate_limit(self):
        self.assertEqual((await self.login("root")).status_code, 200)
        limiter = LoginRateLimiter(window_seconds=60, limit=1, lock_seconds=300)
        with mock.patch.object(sso_routes, "_SSO_START_LIMITER", limiter):
            first = await self.client.post("/api/auth/sso/bind/dingtalk/start")
            second = await self.client.post("/api/auth/sso/bind/dingtalk/start")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 429, second.text)
        self.assertEqual(second.json()["error"], "too_many_attempts")

    async def test_bind_callback_does_not_require_csrf_cookie(self):
        self.assertEqual((await self.login("root")).status_code, 200)
        r = await self.client.post("/api/auth/sso/bind/dingtalk/start")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn(sso_routes.SSO_CSRF_COOKIE, r.cookies)
        state = self.adapter.last_state
        cb = await self.client.get(
            "/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state},
        )
        self.assertEqual(cb.status_code, 302)
        self.assertEqual(cb.headers["location"], "/security?sso_bind=ok")

    # ── M17.22 管理员查看/解绑不存在账号与停用账号 409 ───────────────
    async def test_admin_identity_routes_missing_account_404(self):
        self.assertEqual((await self.login("root")).status_code, 200)
        missing = await self.client.get("/api/auth/accounts/u-missing/identities")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"], "account_not_found")
        missing_del = await self.client.delete("/api/auth/accounts/u-missing/identities/dingtalk")
        self.assertEqual(missing_del.status_code, 404)
        self.assertEqual(missing_del.json()["error"], "account_not_found")

    async def test_admin_unbind_disabled_or_last_login_method_account_409_audited(self):
        self.assertEqual((await self.login("root")).status_code, 200)
        disabled = self.store.create_account(
            "disabled-unbind", "internal", "Disabled", created_by="test",
        )
        disabled_id = disabled["id"] if isinstance(disabled, dict) and "id" in disabled else disabled[0]["id"]
        conn = sqlite3.connect(self.admin_db)
        conn.execute("UPDATE admin_accounts SET status='disabled' WHERE id=?", (disabled_id,))
        conn.commit()
        conn.close()
        self.store.create_account_identity(
            "dingtalk", "sub-disabled-unbind", disabled_id,
            email_at_provider="disabled@example.com", verified_at="2026-12-22T00:00:00Z",
        )
        r = await self.client.delete(f"/api/auth/accounts/{disabled_id}/identities/dingtalk")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "last_login_method")
        self.assertEqual(len(self.store.list_account_identities(disabled_id)), 1)

        # 无密码且仅一个外部身份：管理员解绑同样 409。
        self.adapter.identity = ProviderIdentity(
            provider="dingtalk", subject="sub-passwordless-unbind", email="unbind@example.com",
            email_verified=True, display_name="Unbind",
        )
        async with await self.anonymous() as anon:
            state = await self.start_login(anon)
            cb = await anon.get(
                "/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state},
            )
            self.assertEqual(cb.status_code, 302)
        identity = self.store.get_account_identity("dingtalk", "sub-passwordless-unbind")
        self.assertIsNotNone(identity)
        r2 = await self.client.delete(
            f"/api/auth/accounts/{identity['account_id']}/identities/dingtalk"
        )
        self.assertEqual(r2.status_code, 409, r2.text)
        self.assertEqual(r2.json()["error"], "last_login_method")

        events = self.store.list_auth_events(limit=200, event="identity_unbind")
        self.assertEqual(len(events), 2)
        for event in events:
            self.assertEqual(event["result"], "failed")
            self.assertEqual(event["detail"]["reason"], "last_login_method")
            self.assertEqual(event["detail"]["provider"], "dingtalk")
            self.assertTrue(set(event["detail"]) <= _AUDIT_DETAIL_WHITELIST)
            self.assertNotIn("sub-disabled-unbind", json.dumps(event, ensure_ascii=False))
            self.assertNotIn("sub-passwordless-unbind", json.dumps(event, ensure_ascii=False))

    # ── M17.22 未提供已验证邮箱：补录、验证、邮箱合并 ──────────────────
    async def test_callback_missing_verified_email_redirects_to_sso_email_with_cookie(self):
        async with await self.anonymous() as anon:
            response = await self.start_email_pending(anon)
            set_cookie = "; ".join(response.headers.get_list("set-cookie"))
            self.assertIn(f"{sso_routes.SSO_EMAIL_COOKIE}=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=lax", set_cookie)
            self.assertIn("Path=/api/auth/sso/email", set_cookie)
            self.assertNotIn("Secure", set_cookie)
            self.assertNotIn("agw_session=", set_cookie)
            self.assertNotIn(sso_routes.SSO_CSRF_COOKIE, anon.cookies)
            ticket = anon.cookies.get(sso_routes.SSO_EMAIL_COOKIE)
            self.assertTrue(ticket)
            self.assertNotIn(ticket, response.headers["location"])
            session = await anon.get("/api/auth/session")
            self.assertEqual(session.status_code, 401)
        row = self.email_request()
        self.assertEqual(row["provider"], "dingtalk")
        self.assertEqual(row["external_subject"], "sub-email")
        self.assertEqual(row["email"], None)
        self.assertEqual(row["ticket_hash"], hashlib.sha256(ticket.encode()).hexdigest())
        self.assertNotEqual(row["ticket_hash"], ticket)
        self.assertNotIn(ticket.encode(), Path(self.admin_db).read_bytes())
        required = self.store.list_auth_events(limit=200, event="sso_email_required")
        self.assertEqual(len(required), 1)
        self.assertEqual(required[0]["result"], "pending")
        self.assertEqual(required[0]["detail"]["reason"], "email_missing")
        self.assertEqual(required[0]["detail"]["request_id"], row["id"])
        rendered = json.dumps(required[0]["detail"], ensure_ascii=False)
        self.assertNotIn("sub-email", rendered)
        self.assertNotIn(ticket, rendered)

    async def test_callback_missing_email_sets_secure_cookie_over_https(self):
        self.adapter.identity = ProviderIdentity(
            provider="dingtalk", subject="sub-https-email", email=None,
            email_verified=False,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="https://admin.example.com",
        ) as https_client:
            state = await self.start_login(https_client)
            response = await https_client.get(
                "/api/auth/sso/dingtalk/callback", params={"code": "c", "state": state},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/sso/email")
        set_cookie = "; ".join(response.headers.get_list("set-cookie"))
        self.assertIn(f"{sso_routes.SSO_EMAIL_COOKIE}=", set_cookie)
        self.assertIn("Secure", set_cookie)

    async def test_sso_email_info_without_and_with_pending_cookie(self):
        self.configure_mail()
        async with await self.anonymous() as anon:
            missing = await anon.post("/api/auth/sso/email/info")
            self.assertEqual(missing.status_code, 200)
            self.assertEqual(missing.json(), {"valid": False, "reason": "invalid"})
            await self.start_email_pending(anon)
            info = await anon.post("/api/auth/sso/email/info")
            self.assertEqual(info.status_code, 200, info.text)
            body = info.json()
            self.assertTrue(body["valid"])
            self.assertEqual(body["provider"], "dingtalk")
            self.assertIsInstance(body["expires_at"], int)
            self.assertEqual(body.get("site_name"), "AI Gateway")
            self.assertNotIn("subject", body)
            self.assertNotIn("email", body)
            self.assertNotIn("ticket", body)
            self.assertNotIn("token", body)

    async def test_sso_email_start_and_verify_provisions_account_and_sets_session(self):
        self.configure_mail()
        async with await self.anonymous() as starter:
            await self.start_email_pending(starter)
            start = await starter.post("/api/auth/sso/email/start", json={"email": "new@example.com"})
            self.assertEqual(start.status_code, 200, start.text)
            body = start.json()
            self.assertTrue(body["ok"])
            self.assertIn("验证邮件已发送", body["message"])
            self.assertNotIn("token", start.text.lower())
            self.assertNotIn("/sso/email#", start.text)
            request = self.email_request()
            self.assertEqual(request["email"], "new@example.com")
            self.assertEqual(request["send_count"], 1)
            token = self.email_token(request["id"])
            self.assertNotIn(token.encode(), Path(self.admin_db).read_bytes())
            deliveries = self.raw_rows(
                "SELECT * FROM admin_mail_deliveries WHERE related_kind='sso_email_request'"
            )
            self.assertEqual(len(deliveries), 1)
            self.assertEqual(deliveries[0]["mail_type"], "registration_verify")
            self.assertEqual(deliveries[0]["recipient_email"], "new@example.com")
            payload = mail.get_pending_payload(deliveries[0]["id"])
            self.assertIsNotNone(payload)
            self.assertIn("验证邮箱以继续单点登录", payload.subject)
            self.assertIn("https://admin.example.com/sso/email#token=", payload.text_body)

        async with await self.anonymous() as link_browser:
            verify = await link_browser.post("/api/auth/sso/email/verify", json={"token": token})
            self.assertEqual(verify.status_code, 200, verify.text)
            data = verify.json()
            self.assertEqual(data["ok"], True)
            self.assertEqual(data["path"], "provision")
            self.assertNotIn("token", verify.text.lower())
            set_cookie = "; ".join(verify.headers.get_list("set-cookie"))
            self.assertIn("agw_session=", set_cookie)
            session = await link_browser.get("/api/auth/session")
            self.assertEqual(session.status_code, 200, session.text)
            account = session.json()["account"]
            self.assertEqual(account["email"], "new@example.com")
            self.assertEqual(session.json()["via"], "sso")
            bound = self.store.get_account_identity("dingtalk", "sub-email")
            self.assertEqual(bound["account_id"], account["id"])

        consumed = self.raw_rows(
            "SELECT consumed_at, attempts FROM admin_sso_email_requests WHERE id=?",
            (request["id"],),
        )[0]
        self.assertIsNotNone(consumed["consumed_at"])
        self.assertEqual(consumed["attempts"], 1)
        sent = self.store.list_auth_events(limit=200, event="sso_email_verification_sent")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["detail"]["request_id"], request["id"])
        success = self.store.list_auth_events(limit=200, event="sso_login_success")
        self.assertEqual(success[0]["detail"]["path"], "provision")
        self.assertEqual(success[0]["detail"]["email_source"], "user_verified")
        events = self.raw_rows("SELECT event, detail, login_name FROM admin_auth_events")
        for row in events:
            rendered = json.dumps(dict(row), ensure_ascii=False)
            self.assertNotIn(token, rendered)
            self.assertNotIn("Authorization", rendered)

    async def test_sso_email_verify_merges_existing_local_account(self):
        self.configure_mail()
        account, invite = self.store.create_account(
            "legacy-local", "internal", "Legacy", created_by="bootstrap",
        )
        self.store.accept_invite(invite["token"], TEST_PASSWORD)
        self.store.set_account_email(account["id"], "merge@example.com", verified=True)
        async with await self.anonymous() as starter:
            await self.start_email_pending(starter, ProviderIdentity(
                provider="dingtalk", subject="sub-merge-email", email=None,
                email_verified=False, display_name="Merge",
            ))
            start = await starter.post("/api/auth/sso/email/start", json={"email": "Merge@Example.com"})
            self.assertEqual(start.status_code, 200, start.text)
            request = self.email_request()
            token = self.email_token(request["id"])
        async with await self.anonymous() as link_browser:
            verify = await link_browser.post("/api/auth/sso/email/verify", json={"token": token})
            self.assertEqual(verify.status_code, 200, verify.text)
            data = verify.json()
            self.assertEqual(data["path"], "merge")
            self.assertTrue(data["ok"])
            session = await link_browser.get("/api/auth/session")
            self.assertEqual(session.status_code, 200, session.text)
            self.assertEqual(session.json()["account"]["id"], account["id"])
        bound = self.store.get_account_identity("dingtalk", "sub-merge-email")
        self.assertEqual(bound["account_id"], account["id"])
        bind_events = self.store.list_auth_events(limit=200, event="identity_bind")
        self.assertEqual(bind_events[-1]["detail"]["merge_method"], "email")
        self.assertEqual(bind_events[-1]["detail"]["email_source"], "user_verified")
        success = self.store.list_auth_events(limit=200, event="sso_login_success")
        self.assertEqual(success[0]["detail"]["path"], "merge")
        self.assertEqual(success[0]["detail"]["email_source"], "user_verified")

    async def test_sso_email_verify_token_is_single_use_and_audited(self):
        self.configure_mail()
        async with await self.anonymous() as starter:
            await self.start_email_pending(starter)
            self.assertEqual(
                (await starter.post("/api/auth/sso/email/start", json={"email": "once@example.com"})).status_code,
                200,
            )
            request = self.email_request()
            token = self.email_token(request["id"])
        async with await self.anonymous() as link_browser:
            first = await link_browser.post("/api/auth/sso/email/verify", json={"token": token})
            self.assertEqual(first.status_code, 200, first.text)
        async with await self.anonymous() as second_browser:
            second = await second_browser.post("/api/auth/sso/email/verify", json={"token": token})
            self.assertEqual(second.status_code, 400)
            self.assertEqual(second.json()["error"], "sso_email_used")
            self.assertNotIn(token, second.text)
            session = await second_browser.get("/api/auth/session")
            self.assertEqual(session.status_code, 401)
        denied = self.store.list_auth_events(limit=200, event="sso_login_denied")
        self.assertTrue(denied)
        self.assertEqual(denied[0]["detail"]["reason"], "sso_email_used")
        self.assertNotIn(token, json.dumps(denied[0], ensure_ascii=False))
        rendered = json.dumps(
            [dict(row) for row in self.raw_rows("SELECT detail FROM admin_auth_events")],
            ensure_ascii=False,
        )
        self.assertNotIn(token, rendered)

    async def test_sso_email_start_rejects_missing_ticket_invalid_email_and_expired_ticket(self):
        async with await self.anonymous() as anon:
            missing = await anon.post("/api/auth/sso/email/start", json={"email": "a@example.com"})
            self.assertEqual(missing.status_code, 400)
            self.assertEqual(missing.json()["error"], "sso_email_ticket_invalid")
            await self.start_email_pending(anon)
            bad = await anon.post("/api/auth/sso/email/start", json={"email": "not-an-email"})
            self.assertEqual(bad.status_code, 422)
            self.assertEqual(bad.json()["error"], "invalid_email")
            self.assertEqual(
                self.raw_rows("SELECT COUNT(*) FROM admin_mail_deliveries")[0][0], 0,
            )
            request = self.email_request()
            conn = sqlite3.connect(self.admin_db)
            conn.execute("UPDATE admin_sso_email_requests SET expires_at=1 WHERE id=?", (request["id"],))
            conn.commit()
            conn.close()
            expired = await anon.post("/api/auth/sso/email/start", json={"email": "a@example.com"})
            self.assertEqual(expired.status_code, 400)
            self.assertEqual(expired.json()["error"], "sso_email_ticket_expired")
            info = await anon.post("/api/auth/sso/email/info")
            self.assertEqual(info.json(), {"valid": False, "reason": "expired"})

    async def test_sso_email_verify_rejects_missing_expired_and_unknown_tokens(self):
        self.configure_mail()
        for token in ("", "not-a-token", None):
            async with await self.anonymous() as anon:
                response = await anon.post("/api/auth/sso/email/verify", json={"token": token})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"], "sso_email_invalid")
        async with await self.anonymous() as starter:
            await self.start_email_pending(starter)
            self.assertEqual(
                (await starter.post("/api/auth/sso/email/start", json={"email": "old@example.com"})).status_code,
                200,
            )
            request = self.email_request()
            token = self.email_token(request["id"])
        conn = sqlite3.connect(self.admin_db)
        conn.execute("UPDATE admin_sso_email_requests SET expires_at=1 WHERE id=?", (request["id"],))
        conn.commit()
        conn.close()
        async with await self.anonymous() as anon:
            expired = await anon.post("/api/auth/sso/email/verify", json={"token": token})
        self.assertEqual(expired.status_code, 400)
        self.assertEqual(expired.json()["error"], "sso_email_expired")
        denied = self.store.list_auth_events(limit=200, event="sso_login_denied")
        reasons = [event["detail"]["reason"] for event in denied]
        self.assertIn("sso_email_expired", reasons)
        rendered = json.dumps([dict(row) for row in self.raw_rows(
            "SELECT event, detail FROM admin_auth_events"
        )], ensure_ascii=False)
        self.assertNotIn(token, rendered)

    async def test_sso_email_start_rate_limit_returns_429(self):
        limiter = LoginRateLimiter(window_seconds=600, limit=2, lock_seconds=300)
        with mock.patch.object(sso_routes, "_SSO_EMAIL_LIMITER", limiter):
            async with await self.anonymous() as anon:
                first = await anon.post("/api/auth/sso/email/start", json={"email": "a@example.com"})
                second = await anon.post("/api/auth/sso/email/start", json={"email": "a@example.com"})
                third = await anon.post("/api/auth/sso/email/start", json={"email": "a@example.com"})
        self.assertEqual(first.status_code, 400)
        self.assertEqual(second.status_code, 400)
        self.assertEqual(third.status_code, 429)
        self.assertEqual(third.json()["error"], "too_many_attempts")
        self.assertGreater(third.json()["retry_after"], 0)
        self.assertEqual(third.headers.get("retry-after"), str(third.json()["retry_after"]))

    async def test_sso_email_flow_audit_details_use_whitelist_only(self):
        self.configure_mail()
        async with await self.anonymous() as starter:
            await self.start_email_pending(starter)
            await starter.post("/api/auth/sso/email/start", json={"email": "audit@example.com"})
            request = self.email_request()
            token = self.email_token(request["id"])
        async with await self.anonymous() as link_browser:
            verify = await link_browser.post("/api/auth/sso/email/verify", json={"token": token})
            self.assertEqual(verify.status_code, 200, verify.text)
        rows = self.raw_rows(
            "SELECT event, method, result, detail FROM admin_auth_events WHERE method='sso'"
        )
        self.assertGreaterEqual(len(rows), 4)
        sensitive = (
            token, "audit@example.com", "sub-email", "auth-code",
            "access_token", "refresh_token", "id_token", "authorization_code",
            "token_hash", "ticket_hash",
        )
        for row in rows:
            detail = json.loads(row["detail"] or "{}")
            self.assertTrue(set(detail) <= _AUDIT_DETAIL_WHITELIST, detail)
            rendered = json.dumps(detail, ensure_ascii=False)
            for value in sensitive:
                self.assertNotIn(value, rendered)
            for value in detail.values():
                self.assertIn(type(value), (str, int, bool, type(None)))

    async def test_sso_route_audit_details_never_include_code_state_or_tokens(self):
        code_secret = "auth-code-secret-value"
        async with await self.anonymous() as starter, await self.anonymous() as attacker:
            await starter.get("/api/auth/sso/dingtalk/start")
            state1 = self.adapter.last_state
            await attacker.get(
                "/api/auth/sso/dingtalk/callback",
                params={"code": code_secret, "state": state1},
            )
        self.adapter.error = ProviderError("provider_exchange_failed")
        async with await self.anonymous() as anon:
            await self.start_login(anon)
            state2 = self.adapter.last_state
            resp = await anon.get(
                "/api/auth/sso/dingtalk/callback",
                params={"code": code_secret, "state": state2},
            )
            self.assertEqual(resp.headers["location"], "/?sso_error=sso_provider_error")
        rows = self.raw_rows(
            "SELECT event, method, result, detail FROM admin_auth_events WHERE method='sso'"
        )
        self.assertGreaterEqual(len(rows), 2)
        for row in rows:
            detail = json.loads(row["detail"] or "{}")
            self.assertTrue(set(detail) <= _AUDIT_DETAIL_WHITELIST, detail)
            rendered = json.dumps(dict(row), ensure_ascii=False)
            for sensitive in (
                code_secret, state1, state2, "access_token", "refresh_token",
                "id_token", "authorization_code", "token_hash", "password_hash",
            ):
                self.assertNotIn(sensitive, rendered)
            for value in detail.values():
                self.assertIn(type(value), (str, int, bool, type(None)))



if __name__ == "__main__":
    unittest.main()
