"""M0.1 / 议题 #16：管理面转发网关版本接口的降级分支与权限。"""

from __future__ import annotations

import unittest
from unittest import mock

import httpx

import server.main as main

VERSION_BODY = {
    "version": "0.1.0",
    "build_commit": "a" * 40,
    "started_at": "2026-12-26T00:00:00Z",
    "uptime_seconds": 12,
}


class GatewayVersionForwardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
            "must_change_password": False,
        }
        self.patches = [
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()

    def gateway_client(self, handler):
        return mock.patch.object(
            main,
            "_gateway_client",
            side_effect=lambda timeout=5.0: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    async def test_forwards_version_and_returns_four_fields(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "http://127.0.0.1:18080/admin/version")
            self.assertEqual(request.headers.get("authorization"), "Bearer gw-admin-token")
            self.assertEqual(request.headers.get("accept"), "application/json")
            return httpx.Response(200, json=VERSION_BODY)

        with self.gateway_client(handler):
            response = await self.client.get("/api/gateway/version")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), VERSION_BODY)

    async def test_returns_503_when_management_gateway_token_not_configured(self) -> None:
        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            with mock.patch.object(main, "_gateway_client", side_effect=AssertionError("不应请求网关")):
                response = await self.client.get("/api/gateway/version")

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {"error": "admin_token_not_configured"})

    async def test_returns_502_when_gateway_unreachable(self) -> None:
        def boom(timeout=5.0):
            raise httpx.ConnectError("connect failed")

        with mock.patch.object(main, "_gateway_client", side_effect=boom):
            response = await self.client.get("/api/gateway/version")

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json(), {"error": "gateway_unreachable", "detail": "ConnectError"})

    async def test_passes_through_gateway_404_and_translates_401(self) -> None:
        with self.gateway_client(lambda request: httpx.Response(404, json={"error": "admin_surface_disabled"})):
            response = await self.client.get("/api/gateway/version")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json(), {"error": "admin_surface_disabled"})

        with self.gateway_client(
            lambda request: httpx.Response(
                401,
                json={"type": "error", "error": {"type": "authentication_error", "message": "invalid admin token"}},
            )
        ):
            response = await self.client.get("/api/gateway/version")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {"error": "gateway_auth_failed"})

    async def test_internal_member_without_system_read_gets_403(self) -> None:
        with mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "internal_member"):
            response = await self.client.get("/api/gateway/version")

        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["error"], "forbidden")
        self.assertEqual(response.json()["action"], "system.read")


if __name__ == "__main__":
    unittest.main()
