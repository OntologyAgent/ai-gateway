"""管理面认证路由接口级单测：登录/会话/账号/邀请/改密/二次验证/找回密码（ASGI 真路由 + 临时管理库）。"""

from __future__ import annotations

import json
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.parse import unquote

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import password_reset as password_reset_routes
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from tests.backend.confirm_fixture import confirm_headers


PASSWORD = "StrongPassw0rd!"


class AuthApiTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = root["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(Path(self.tmp.name) / "reg.db")),
            mock.patch.object(main, "KEYS_DB", str(Path(self.tmp.name) / "keys.db")),
            mock.patch.object(main, "USAGE_DB", str(Path(self.tmp.name) / "usage.db")),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(password_reset_routes, "_FORGOT_LIMITER", LoginRateLimiter(window_seconds=900, limit=10, lock_seconds=900)),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def login(self, name: str = "root", password: str = PASSWORD):
        return await self.client.post("/api/auth/login", json={"username": name, "password": password})

    async def accept_invite(self, token: str, password: str) -> httpx.Response:
        """用独立匿名客户端接受邀请，避免签发的新会话覆盖已登录管理员 Cookie。"""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            return await client.post(
                "/api/auth/invite/accept", json={"token": token, "password": password}
            )

    async def test_login_session_and_logout(self):
        response = await self.client.get("/api/auth/session")
        self.assertEqual(response.status_code, 401)

        bad = await self.login(password="wrong-password-123")
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(bad.json()["error"], "invalid_credentials")

        ok = await self.login()
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["account"]["login_name"], "root")
        self.assertEqual(body["account"]["role"], "platform_admin")
        self.assertIn("system.read", body["permissions"]["actions"])
        self.assertIn(main.COOKIE_NAME, self.client.cookies)

        session = await self.client.get("/api/auth/session")
        self.assertEqual(session.status_code, 200, session.text)
        self.assertEqual(session.json()["account"]["id"], self.root_id)

        matrix = await self.client.get("/api/auth/permissions")
        self.assertEqual(matrix.status_code, 200, matrix.text)
        self.assertIn("roles", matrix.json())

        accounts = await self.client.get("/api/auth/accounts")
        self.assertEqual(accounts.status_code, 200, accounts.text)
        self.assertEqual([a["login_name"] for a in accounts.json()["accounts"]], ["root"])

        out = await self.client.post("/api/auth/logout")
        self.assertEqual(out.status_code, 200)
        self.assertFalse(out.json()["authenticated"])
        again = await self.client.get("/api/auth/session")
        self.assertEqual(again.status_code, 401)

    async def test_link_existing_user_auth_detail_and_admin_sessions(self):
        self.assertEqual((await self.login()).status_code, 200)
        keys = Path(self.tmp.name) / "keys.db"
        conn = sqlite3.connect(keys)
        conn.execute(
            "CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT, login_name TEXT, display_name TEXT, name TEXT)"
        )
        conn.execute("INSERT INTO users VALUES ('u-link','internal','linkuser','Link User','Link User')")
        conn.commit(); conn.close()

        link_body = {"user_id": "u-link", "login_name": "linkuser", "display_name": "Link User", "kind": "internal", "role": "internal_readonly"}
        created = await self.client.post(
            "/api/auth/accounts",
            json=link_body,
            headers=await confirm_headers(self.client, "account_create", "linkuser", link_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["account"]["id"], "u-link")
        self.assertEqual(created.json()["account"]["role"], "internal_readonly")
        self.assertTrue(created.json()["invite"]["token"])
        again = await self.client.post("/api/auth/accounts", json={"user_id": "u-link", "login_name": "linkuser"})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["error"], "account_exists")
        missing = await self.client.post("/api/auth/accounts", json={"user_id": "u-missing", "login_name": "x"})
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"], "user_not_found")
        unknown = await self.client.get("/api/auth/accounts/no-such")
        self.assertEqual(unknown.status_code, 404)

        detail = await self.client.get("/api/auth/accounts/u-link")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["account"]["login_name"], "linkuser")
        self.assertEqual(detail.json()["account"]["role"], "internal_readonly")
        self.assertIn("email", detail.json()["account"])
        self.assertIn("email_verified_at", detail.json()["account"])
        self.assertEqual(detail.json()["sessions"], [])

        self.store.accept_invite(created.json()["invite"]["token"], PASSWORD)
        first = self.store.create_session("u-link", "127.0.0.1", "ua-1")
        listed = await self.client.get("/api/auth/accounts/u-link")
        sessions = listed.json()["sessions"]
        self.assertEqual(len(sessions), 1)
        revoked = await self.client.delete(f"/api/auth/accounts/u-link/sessions/{sessions[0]['id']}")
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertTrue(revoked.json()["revoked"])
        self.assertIsNone(self.store.resolve_session(first["token"]))
        missing_session = await self.client.delete("/api/auth/accounts/u-link/sessions/no-such")
        self.assertEqual(missing_session.status_code, 404)

        second = self.store.create_session("u-link", "127.0.0.1", "ua-2")
        revoked_all = await self.client.post("/api/auth/accounts/u-link/sessions/revoke-all")
        self.assertEqual(revoked_all.status_code, 200, revoked_all.text)
        self.assertEqual(revoked_all.json()["revoked"], 1)
        self.assertIsNone(self.store.resolve_session(second["token"]))
        detail_after = await self.client.get("/api/auth/accounts/u-link")
        self.assertEqual(detail_after.json()["sessions"], [])
        events = await self.client.get("/api/auth/events?limit=50")
        self.assertTrue(any(e["event"] == "session_revoked" and e["target_account_id"] == "u-link" for e in events.json()["events"]))

    async def test_account_invite_role_toggle_and_events(self):
        self.assertEqual((await self.login()).status_code, 200)
        create_body = {"login_name": "ops.user", "display_name": "运维", "kind": "internal", "role": "ops", "invite": True}
        created = await self.client.post(
            "/api/auth/accounts",
            json=create_body,
            headers=await confirm_headers(self.client, "account_create", "ops.user", create_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        account = created.json()["account"]
        token = created.json()["invite"]["token"]
        self.assertEqual(account["role"], "ops")
        self.assertIn("email", account)
        self.assertIsNone(created.json()["delivery"])

        info = await self.client.post("/api/auth/invite/info", json={"token": token})
        self.assertEqual(info.status_code, 200, info.text)
        self.assertTrue(info.json()["valid"])
        self.assertEqual(info.json()["target_type"], "account")
        self.assertEqual(info.json()["login_name"], "ops.user")
        self.assertTrue(info.json()["requires_password"])
        weak = await self.accept_invite(token, "short")
        self.assertEqual(weak.status_code, 400)
        accepted = await self.accept_invite(token, PASSWORD)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertTrue(accepted.json()["activated"])
        self.assertIn(main.COOKIE_NAME, accepted.headers.get("set-cookie", ""))
        reused = await self.accept_invite(token, PASSWORD)
        self.assertEqual(reused.status_code, 400)

        bad_role = await self.client.post(f"/api/auth/accounts/{account['id']}/role", json={"role": "nope"})
        self.assertEqual(bad_role.status_code, 422)
        bad_role_body = bad_role.json()
        self.assertEqual(bad_role_body["error"], "form_validation_failed")
        self.assertIn("role", {item["field"] for item in bad_role_body["errors"]})
        role_body = {"role": "internal_readonly"}
        changed = await self.client.post(
            f"/api/auth/accounts/{account['id']}/role",
            json=role_body,
            headers=await confirm_headers(self.client, "account_role", account["id"], role_body),
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["before"], "ops")
        self.assertEqual(changed.json()["account"]["role"], "internal_readonly")

        wrong_admin = await self.client.post(
            f"/api/auth/accounts/{account['id']}/reset-password",
            json={"admin_password": "bad-password", "new_password": PASSWORD},
        )
        self.assertEqual(wrong_admin.status_code, 403)
        reset_body = {"admin_password": PASSWORD, "new_password": PASSWORD}
        reset = await self.client.post(
            f"/api/auth/accounts/{account['id']}/reset-password",
            json=reset_body,
            headers=await confirm_headers(self.client, "account_reset_password", account["id"], reset_body),
        )
        self.assertEqual(reset.status_code, 200, reset.text)

        disabled = await self.client.post(
            f"/api/auth/accounts/{account['id']}/disable",
            headers=await confirm_headers(self.client, "account_disable", account["id"], {}),
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(disabled.json()["account"]["status"], "disabled")
        enabled = await self.client.post(
            f"/api/auth/accounts/{account['id']}/enable",
            headers=await confirm_headers(self.client, "account_enable", account["id"], {}),
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertEqual(enabled.json()["account"]["status"], "active")
        reinvite_active = await self.client.post(
            f"/api/auth/accounts/{account['id']}/invite",
            headers=await confirm_headers(self.client, "account_invite", account["id"], {}),
        )
        self.assertEqual(reinvite_active.status_code, 409)
        self.assertEqual(reinvite_active.json()["error"], "account_active")
        await self.client.post(
            f"/api/auth/accounts/{account['id']}/disable",
            headers=await confirm_headers(self.client, "account_disable", account["id"], {}),
        )
        reinvite = await self.client.post(
            f"/api/auth/accounts/{account['id']}/invite",
            headers=await confirm_headers(self.client, "account_invite", account["id"], {}),
        )
        self.assertEqual(reinvite.status_code, 200, reinvite.text)
        self.assertTrue(reinvite.json()["invite"]["token"])
        self.assertIsNone(reinvite.json()["delivery"])
        enabled_again = await self.client.post(
            f"/api/auth/accounts/{account['id']}/enable",
            headers=await confirm_headers(self.client, "account_enable", account["id"], {}),
        )
        self.assertEqual(enabled_again.status_code, 200, enabled_again.text)
        self.assertEqual(enabled_again.json()["account"]["status"], "invited")

        sessions = await self.client.get("/api/auth/sessions")
        self.assertEqual(sessions.status_code, 200, sessions.text)
        self.assertEqual(len(sessions.json()["sessions"]), 1)
        missing = await self.client.delete("/api/auth/sessions/sess_missing")
        self.assertEqual(missing.status_code, 404)
        others = await self.client.post("/api/auth/sessions/revoke-others")
        self.assertEqual(others.status_code, 200, others.text)
        self.assertEqual(others.json()["revoked"], 0)

        events = await self.client.get("/api/auth/events?limit=100")
        self.assertEqual(events.status_code, 200, events.text)
        kinds = {e["event"] for e in events.json()["events"]}
        self.assertIn("login_success", kinds)
        self.assertIn("account_created", kinds)

        last_admin = await self.client.post(
            f"/api/auth/accounts/{self.root_id}/role",
            json={"role": "ops"},
            headers=await confirm_headers(self.client, "account_role", self.root_id, {"role": "ops"}),
        )
        self.assertEqual(last_admin.status_code, 409)
        last_disable = await self.client.post(
            f"/api/auth/accounts/{self.root_id}/disable",
            headers=await confirm_headers(self.client, "account_disable", self.root_id, {}),
        )
        self.assertEqual(last_disable.status_code, 409)

        revoked = await self.client.delete(f"/api/auth/sessions/{sessions.json()['sessions'][0]['id']}")
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual((await self.client.get("/api/auth/session")).status_code, 401)

    async def test_reauth_and_change_password(self):
        self.assertEqual((await self.login()).status_code, 200)
        missing = await self.client.post("/api/auth/reauth", json={})
        self.assertEqual(missing.status_code, 400)

        plan = "plan-token"
        main._plans[plan] = {
            "doc": {"ops": [{"op": "key.create"}]},
            "expires_at": time.time() + 60,
            "used": False,
        }
        bad = await self.client.post("/api/auth/reauth", json={"password": "wrong", "change_token": plan})
        self.assertEqual(bad.status_code, 401)
        good = await self.client.post("/api/auth/reauth", json={"password": PASSWORD, "change_token": plan})
        self.assertEqual(good.status_code, 200, good.text)
        self.assertTrue(good.json()["reauth_token"])

        plain_plan = "plan-plain"
        main._plans[plain_plan] = {
            "doc": {"ops": [{"op": "setting.upsert"}]},
            "expires_at": time.time() + 60,
            "used": False,
        }
        not_needed = await self.client.post("/api/auth/reauth", json={"password": PASSWORD, "change_token": plain_plan})
        self.assertEqual(not_needed.status_code, 422)
        self.assertEqual(not_needed.json()["error"], "reauth_not_required")
        expired = await self.client.post("/api/auth/reauth", json={"password": PASSWORD, "change_token": "nope"})
        self.assertEqual(expired.status_code, 422)

        wrong_current = await self.client.post(
            "/api/auth/password/change", json={"current_password": "wrong", "new_password": PASSWORD}
        )
        self.assertEqual(wrong_current.status_code, 400)
        changed = await self.client.post(
            "/api/auth/password/change",
            json={"current_password": PASSWORD, "new_password": "NewStrongPassw0rd!"},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertFalse(changed.json()["must_change_password"])
        self.assertEqual((await self.client.get("/api/auth/session")).status_code, 200)

    async def test_login_audit_records_session_id(self):
        ok = await self.login()
        self.assertEqual(ok.status_code, 200, ok.text)
        sessions = await self.client.get("/api/auth/sessions")
        self.assertEqual(sessions.status_code, 200, sessions.text)
        current = next(s for s in sessions.json()["sessions"] if s["is_current"])
        events = await self.client.get("/api/auth/events?event=login_success")
        self.assertEqual(events.status_code, 200, events.text)
        rows = events.json()["events"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["detail"]["session_id"], current["id"])

    async def test_forgot_password_limiter_is_uniform_for_known_and_unknown(self):
        self.assertEqual((await self.login()).status_code, 200)
        create_body = {"login_name": "ext.user", "display_name": "外部用户", "kind": "external", "invite": True}
        created = await self.client.post(
            "/api/auth/accounts",
            json=create_body,
            headers=await confirm_headers(self.client, "account_create", "ext.user", create_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        token = created.json()["invite"]["token"]
        self.assertEqual(
            (await self.accept_invite(token, PASSWORD)).status_code,
            200,
        )

        async def check(login_name: str) -> None:
            limiter = LoginRateLimiter(window_seconds=900, limit=3, lock_seconds=900)
            with mock.patch.object(password_reset_routes, "_FORGOT_LIMITER", limiter):
                for _ in range(3):
                    response = await self.client.post("/api/auth/forgot-password", json={"login_name": login_name})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), {"ok": True, "message": password_reset_routes.GENERIC_MESSAGE})
                blocked = await self.client.post("/api/auth/forgot-password", json={"login_name": login_name})
                self.assertEqual(blocked.status_code, 429)
                self.assertIn("Retry-After", blocked.headers)

        await check("nobody")
        await check("ext.user")

    async def test_reset_link_internal_account_and_non_admin_forbidden(self):
        self.assertEqual((await self.login()).status_code, 200)
        internal = await self.client.post(f"/api/auth/accounts/{self.root_id}/reset-link")
        self.assertEqual(internal.status_code, 400, internal.text)
        self.assertEqual(internal.json()["error"], "reset_not_applicable")

        member, invite = self.store.create_account(
            "reset.member", "internal", "Reset Member", created_by=self.root_id,
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        self.perm.set_role(member["id"], "internal_member", updated_by="test")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            login = await client.post(
                "/api/auth/login", json={"username": "reset.member", "password": PASSWORD},
            )
            self.assertEqual(login.status_code, 200, login.text)
            denied = await client.post(f"/api/auth/accounts/{self.root_id}/reset-link")
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json().get("action"), "account.write")

    async def test_non_platform_admin_account_write_routes_forbidden(self):
        member, invite = self.store.create_account(
            "member.ui", "internal", "Member UI", created_by=self.root_id,
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        self.perm.set_role(member["id"], "internal_member", updated_by="test")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            login = await client.post(
                "/api/auth/login", json={"username": "member.ui", "password": PASSWORD},
            )
            self.assertEqual(login.status_code, 200, login.text)
            attempts = [
                await client.post("/api/auth/accounts", json={"login_name": "forbidden.create"}),
                await client.post(f"/api/auth/accounts/{self.root_id}/invite"),
                await client.post(
                    f"/api/auth/accounts/{self.root_id}/invitations/inv_missing/revoke"
                ),
            ]
            for response in attempts:
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json().get("action"), "account.write")
            self.assertIsNone(self.store.find_account_by_login("forbidden.create"))

    async def test_sso_session_reports_via_and_rejects_password_change(self):
        self.assertEqual((await self.login()).status_code, 200)
        sso = self.store.create_session(self.root_id, "127.0.0.1", "ua", via="sso")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://test",
            cookies={main.COOKIE_NAME: sso["token"]},
        ) as client:
            session = await client.get("/api/auth/session")
            self.assertEqual(session.status_code, 200, session.text)
            self.assertEqual(session.json()["via"], "sso")
            sessions = await client.get("/api/auth/sessions")
            self.assertEqual(sessions.status_code, 200, sessions.text)
            current = next(row for row in sessions.json()["sessions"] if row["is_current"])
            self.assertEqual(current["via"], "sso")
            with mock.patch(
                "server.system.alerts.notify_security_event", new=mock.AsyncMock(),
            ) as notify:
                denied = await client.post(
                    "/api/auth/password/change",
                    json={"current_password": PASSWORD, "new_password": "NewStrongPassw0rd!"},
                )
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json()["error"], "password_change_requires_password")
            notify.assert_not_awaited()
        self.assertTrue(self.store.authenticate_password("root", PASSWORD))
        self.assertEqual(self.store.list_auth_events(event="password_changed"), [])

    async def test_password_change_keeps_current_revokes_others_and_notifies_once(self):
        self.assertEqual((await self.login()).status_code, 200)
        with mock.patch.dict("os.environ", {"MAX_SESSIONS_PER_ACCOUNT": "5"}):
            other = self.store.create_session(self.root_id, "10.0.0.2", "other")
        with mock.patch(
            "server.system.alerts.notify_security_event", new=mock.AsyncMock(),
        ) as notify:
            changed = await self.client.post(
                "/api/auth/password/change",
                json={"current_password": PASSWORD, "new_password": "NewStrongPassw0rd!"},
            )
            self.assertEqual(changed.status_code, 200, changed.text)
            notify.assert_awaited_once()
        self.assertTrue(self.store.authenticate_password("root", "NewStrongPassw0rd!"))
        self.assertFalse(self.store.authenticate_password("root", PASSWORD))
        self.assertIsNone(self.store.resolve_session(other["token"]))
        self.assertEqual((await self.client.get("/api/auth/session")).status_code, 200)
        events = self.store.list_auth_events(event="password_changed")
        self.assertEqual(len(events), 1)
        blob = json.dumps(events, ensure_ascii=False, default=str)
        self.assertNotIn(PASSWORD, blob)
        self.assertNotIn("NewStrongPassw0rd!", blob)
        self.assertNotIn("$argon2id$", blob)
        self.assertEqual(events[0]["detail"].get("revoked_other_sessions"), 1)
        for body, code in (
            ({"current_password": 123, "new_password": "AnotherStrongPassw0rd!"}, "current_password_invalid"),
            ({"current_password": "NewStrongPassw0rd!", "new_password": 123}, "password_policy"),
            ({"current_password": "NewStrongPassw0rd!", "new_password": "x" * 129}, "password_policy"),
        ):
            with self.subTest(code=code):
                response = await self.client.post("/api/auth/password/change", json=body)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["error"], code)

    async def test_invite_accept_cookie_yields_valid_password_session(self):
        self.assertEqual((await self.login()).status_code, 200)
        create_body = {"login_name": "cookie.user", "display_name": "Cookie", "kind": "internal", "role": "ops", "invite": True}
        created = await self.client.post(
            "/api/auth/accounts",
            json=create_body,
            headers=await confirm_headers(self.client, "account_create", "cookie.user", create_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        token = created.json()["invite"]["token"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as invitee:
            accepted = await invitee.post(
                "/api/auth/invite/accept", json={"token": token, "password": PASSWORD},
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json(), {"activated": True, "login_name": "cookie.user"})
            self.assertIn(main.COOKIE_NAME, invitee.cookies)
            session = await invitee.get("/api/auth/session")
            self.assertEqual(session.status_code, 200, session.text)
            self.assertEqual(session.json()["via"], "password")
            self.assertEqual(session.json()["account"]["login_name"], "cookie.user")
            # 管理员会话未被覆盖
            self.assertEqual((await self.client.get("/api/auth/session")).json()["account"]["login_name"], "root")

    async def test_admin_reset_password_rate_limited_and_audits_failures(self):
        self.assertEqual((await self.login()).status_code, 200)
        create_body = {"login_name": "ops.reset", "display_name": "运维", "kind": "internal", "role": "ops", "invite": True}
        created = await self.client.post(
            "/api/auth/accounts",
            json=create_body,
            headers=await confirm_headers(self.client, "account_create", "ops.reset", create_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        target = created.json()["account"]
        token = created.json()["invite"]["token"]
        self.assertEqual(
            (await self.accept_invite(token, PASSWORD)).status_code,
            200,
        )

        limiter = LoginRateLimiter(limit=2, lock_seconds=900)
        with mock.patch.object(main, "_REAUTH_LIMITER", limiter):
            for _ in range(2):
                bad = await self.client.post(
                    f"/api/auth/accounts/{target['id']}/reset-password",
                    json={"admin_password": "wrong-password", "new_password": "NewStrongPassw0rd!"},
                )
                self.assertEqual(bad.status_code, 403)
            blocked = await self.client.post(
                f"/api/auth/accounts/{target['id']}/reset-password",
                json={"admin_password": PASSWORD, "new_password": "NewStrongPassw0rd!"},
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked.headers)
        failures = self.store.list_auth_events(limit=20, event="reauth_failed")
        self.assertEqual(len(failures), 2)
        self.assertEqual(failures[0]["detail"]["scope"], "account.reset_password")
        self.assertEqual(failures[0]["actor_id"], self.root_id)

        reset_body = {"admin_password": PASSWORD, "new_password": "NewStrongPassw0rd!"}
        with mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(limit=2, lock_seconds=900)):
            ok = await self.client.post(
                f"/api/auth/accounts/{target['id']}/reset-password",
                json=reset_body,
                headers=await confirm_headers(self.client, "account_reset_password", target["id"], reset_body),
            )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(self.store.get_account(target["id"])["must_change_password"])

    async def test_account_security_writes_fail_closed_when_audit_fails(self):
        self.assertEqual((await self.login()).status_code, 200)
        create_body = {"login_name": "audit.target", "display_name": "目标", "kind": "internal", "role": "ops", "invite": True}
        created = await self.client.post(
            "/api/auth/accounts",
            json=create_body,
            headers=await confirm_headers(self.client, "account_create", "audit.target", create_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        target = created.json()["account"]
        token = created.json()["invite"]["token"]
        self.assertEqual(
            (await self.accept_invite(token, PASSWORD)).status_code,
            200,
        )

        reset_body = {"admin_password": PASSWORD, "new_password": "NewStrongPassw0rd!"}
        reset_headers = await confirm_headers(self.client, "account_reset_password", target["id"], reset_body)
        with mock.patch.object(self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down")):
            reset = await self.client.post(
                f"/api/auth/accounts/{target['id']}/reset-password",
                json=reset_body,
                headers=reset_headers,
            )
        self.assertEqual(reset.status_code, 503)
        self.assertFalse(self.store.get_account(target["id"])["must_change_password"])
        self.assertTrue(self.store.verify_account_password(target["id"], PASSWORD))

        disable_headers = await confirm_headers(self.client, "account_disable", target["id"], {})
        with mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()):
            with mock.patch.object(self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down")):
                disabled = await self.client.post(
                    f"/api/auth/accounts/{target['id']}/disable", headers=disable_headers,
                )
        self.assertEqual(disabled.status_code, 503)
        self.assertEqual(self.store.get_account(target["id"])["status"], "active")

        # 账号创建与邀请：审计失败整笔回滚
        rollback_body = {"login_name": "rollback.create", "display_name": "回滚", "kind": "internal", "role": "ops", "invite": True}
        rollback_headers = await confirm_headers(self.client, "account_create", "rollback.create", rollback_body)
        with mock.patch.object(self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down")):
            create_failed = await self.client.post(
                "/api/auth/accounts",
                json=rollback_body,
                headers=rollback_headers,
            )
        self.assertEqual(create_failed.status_code, 503)
        self.assertIsNone(self.store.find_account_by_login("rollback.create"))

        pending, pending_invite = self.store.create_account(
            "rollback.invite", "internal", "待重发", created_by=self.root_id,
        )

        def invitation_count(account_id: str) -> int:
            conn = sqlite3.connect(self.admin)
            try:
                return conn.execute(
                    "SELECT COUNT(*) FROM admin_invitations WHERE target_type='account' AND account_id=?",
                    (account_id,),
                ).fetchone()[0]
            finally:
                conn.close()

        before_invitations = invitation_count(pending["id"])
        invite_headers = await confirm_headers(self.client, "account_invite", pending["id"], {})
        with mock.patch.object(self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down")):
            invite_failed = await self.client.post(
                f"/api/auth/accounts/{pending['id']}/invite", headers=invite_headers,
            )
        self.assertEqual(invite_failed.status_code, 503)
        self.assertEqual(invitation_count(pending["id"]), before_invitations)
        self.assertTrue(self.store.get_invite_info(pending_invite["token"])["valid"])

        # 会话撤销：审计失败不撤销会话
        target_session = self.store.create_session(target["id"], "10.0.0.8", "ua")
        with mock.patch.object(self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down")):
            revoke_failed = await self.client.delete(
                f"/api/auth/accounts/{target['id']}/sessions/{target_session['id']}"
            )
        self.assertEqual(revoke_failed.status_code, 503)
        self.assertIsNotNone(self.store.resolve_session(target_session["token"]))

        # 自行改密：审计失败不修改密码、不撤销其他会话
        with mock.patch.object(self.store, "record_auth_event", side_effect=sqlite3.OperationalError("audit down")):
            change_failed = await self.client.post(
                "/api/auth/password/change",
                json={"current_password": PASSWORD, "new_password": "NewStrongPassw0rd!"},
            )
        self.assertEqual(change_failed.status_code, 503)
        self.assertTrue(self.store.authenticate_password("root", PASSWORD))
        self.assertFalse(self.store.authenticate_password("root", "NewStrongPassw0rd!"))

    async def test_forgot_and_reset_password_flow(self):
        self.assertEqual((await self.login()).status_code, 200)
        create_body = {"login_name": "ext.user", "display_name": "外部用户", "kind": "external", "invite": True}
        created = await self.client.post(
            "/api/auth/accounts",
            json=create_body,
            headers=await confirm_headers(self.client, "account_create", "ext.user", create_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        ext = created.json()["account"]
        token = created.json()["invite"]["token"]
        accepted = await self.accept_invite(token, PASSWORD)
        self.assertEqual(accepted.status_code, 200, accepted.text)

        unknown = await self.client.post("/api/auth/forgot-password", json={"login_name": "nobody"})
        self.assertEqual(unknown.status_code, 200)
        self.assertTrue(unknown.json()["ok"])
        known = await self.client.post("/api/auth/forgot-password", json={"login_name": "ext.user"})
        self.assertEqual(known.status_code, 200)
        self.assertIn("message", known.json())

        link_response = await self.client.post(f"/api/auth/accounts/{ext['id']}/reset-link")
        self.assertEqual(link_response.status_code, 200, link_response.text)
        link = link_response.json()["link"]
        self.assertTrue(link.startswith("/reset-password#token="))
        reset_token = unquote(link.split("#token=", 1)[1])

        info = await self.client.post("/api/auth/reset-password/info", json={"token": reset_token})
        self.assertEqual(info.status_code, 200, info.text)
        self.assertTrue(info.json()["valid"])
        self.assertEqual(info.json()["login_name"], "ext.user")
        invalid = await self.client.post("/api/auth/reset-password/info", json={"token": "invalid"})
        self.assertEqual(invalid.status_code, 200)
        self.assertFalse(invalid.json()["valid"])

        mismatch = await self.client.post(
            "/api/auth/reset-password/accept",
            json={"token": reset_token, "password": "NewStrongPassw0rd!", "confirm_password": "different"},
        )
        self.assertEqual(mismatch.status_code, 400)
        empty = await self.client.post("/api/auth/reset-password/accept", json={"token": reset_token, "password": ""})
        self.assertEqual(empty.status_code, 400)
        complete = await self.client.post(
            "/api/auth/reset-password/accept",
            json={"token": reset_token, "password": "NewStrongPassw0rd!", "confirm_password": "NewStrongPassw0rd!"},
        )
        self.assertEqual(complete.status_code, 200, complete.text)
        self.assertEqual(complete.json()["login_name"], "ext.user")
        replay = await self.client.post(
            "/api/auth/reset-password/accept",
            json={"token": reset_token, "password": "NewStrongPassw0rd!"},
        )
        self.assertEqual(replay.status_code, 400)

        fresh = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")
        try:
            login = await fresh.post("/api/auth/login", json={"username": "ext.user", "password": "NewStrongPassw0rd!"})
            self.assertEqual(login.status_code, 200, login.text)
            self.assertIsNone(login.json()["account"]["role"])
        finally:
            await fresh.aclose()


    async def test_lifecycle_manual_run_requires_reauth_and_full_permissions(self):
        self.assertEqual((await self.login()).status_code, 200)
        # 确认预览要读登记库快照来投影生命周期三项信息：补最小登记库夹具。
        conn = sqlite3.connect(main.REGISTRY_DB)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, enabled INTEGER);"
        )
        conn.commit()
        conn.close()
        bad = await self.client.post(
            "/api/auth/reauth", json={"password": "wrong", "purpose": "subscription_lifecycle"}
        )
        self.assertEqual(bad.status_code, 401)
        issued = await self.client.post(
            "/api/auth/reauth", json={"password": PASSWORD, "purpose": "subscription_lifecycle"}
        )
        self.assertEqual(issued.status_code, 200, issued.text)
        token = issued.json()["reauth_token"]

        missing = await self.client.post("/api/subscriptions/lifecycle/run")
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "reauth_required")

        calls: list[tuple] = []

        async def run_once(*args, **kwargs):
            calls.append((args, kwargs))
            return {"ok": True, "status": "done", "checked": 0, "renewed": 0, "invalidated": 0}

        with (
            mock.patch.dict("os.environ", {"SUBSCRIPTION_RENEW_BEFORE_HOURS": "72"}),
            mock.patch.object(main.subscription_lifecycle_service, "run_once", new=run_once),
        ):
            ok = await self.client.post(
                "/api/subscriptions/lifecycle/run",
                headers={
                    **await confirm_headers(self.client, "subscription_lifecycle_run", "subscriptions", {}),
                    "x-reauth-token": token,
                },
            )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["status"], "done")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["renew_before_hours"], 72)
        self.assertEqual(calls[0][1]["actor"], self.root_id)
        reused = await self.client.post(
            "/api/subscriptions/lifecycle/run", headers={"x-reauth-token": token}
        )
        self.assertEqual(reused.status_code, 403)
        self.assertEqual(reused.json()["error"], "reauth_consumed")

        self.perm.set_role(self.root_id, "cost_admin", updated_by="test")
        denied = await self.client.post("/api/subscriptions/lifecycle/run")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["action"], "config.write")
