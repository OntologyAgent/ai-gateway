"""bootstrap_admin 邀请链接端到端：invite/info、invite/accept 激活并授予 platform_admin。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

import httpx

import server.main as main
from server import bootstrap_admin
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter

PASSWORD = "BootstrapPassw0rd!2026"


class BootstrapInviteFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.admin_db = str(Path(self.tmp.name) / "admin.db")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = bootstrap_admin.main([
                "--db", self.admin_db,
                "--login-name", "first-admin",
                "--display-name", "首个管理员",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue().strip())
        self.assertTrue(payload["created"])
        self.assertTrue(payload["invite"]["link"].startswith("/accept-invite#token="))
        self.assertTrue(payload["invite"]["token"])
        self.assertNotIn("password_hash", out.getvalue())
        self.invite = payload["invite"]
        self.account_id = payload["account"]["id"]
        self.store = AuthStore(self.admin_db)
        self.perm = PermissionStore(self.admin_db)
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", self.admin_db),
            mock.patch.object(main, "KEYS_DB", str(Path(self.tmp.name) / "keys.db")),
            mock.patch.object(main, "REGISTRY_DB", str(Path(self.tmp.name) / "reg.db")),
            mock.patch.object(main, "USAGE_DB", str(Path(self.tmp.name) / "usage.db")),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def test_bootstrap_invite_link_activates_platform_admin(self) -> None:
        token = unquote(self.invite["link"].split("#token=", 1)[1])
        self.assertEqual(token, self.invite["token"])
        info = await self.client.post("/api/auth/invite/info", json={"token": token})
        self.assertEqual(info.status_code, 200, info.text)
        body = info.json()
        self.assertTrue(body["valid"])
        self.assertEqual(body["target_type"], "account")
        self.assertEqual(body["login_name"], "first-admin")
        self.assertTrue(body["requires_password"])
        self.assertNotIn(token, info.text)

        accepted = await self.client.post(
            "/api/auth/invite/accept", json={"token": token, "password": PASSWORD},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json(), {"activated": True, "login_name": "first-admin"})
        self.assertIn("agw_session=", accepted.headers.get("set-cookie", ""))
        self.assertEqual(
            PermissionStore(self.admin_db).get_role(self.account_id), "platform_admin",
        )

        session = await self.client.get("/api/auth/session")
        self.assertEqual(session.status_code, 200, session.text)
        self.assertEqual(session.json()["account"]["login_name"], "first-admin")
        self.assertEqual(session.json()["via"], "password")
        self.assertIn("account.write", session.json()["permissions"]["actions"])

        fresh = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        )
        try:
            login = await fresh.post(
                "/api/auth/login", json={"username": "first-admin", "password": PASSWORD},
            )
            self.assertEqual(login.status_code, 200, login.text)
            self.assertEqual(login.json()["account"]["role"], "platform_admin")
            self.assertIn("account.write", login.json()["permissions"]["actions"])
        finally:
            await fresh.aclose()


if __name__ == "__main__":
    unittest.main()
