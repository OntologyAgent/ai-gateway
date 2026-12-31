"""议题 #18：网关管理令牌错误与管理面会话失效的区分、重载审计。"""

from __future__ import annotations

import unittest
from unittest import mock

import httpx

import server.main as main
from server.system import catalog_governance as governance
from server.system import model_sync
from tests.backend.confirm_fixture import confirm_headers

ADMIN_TOKEN_ERROR_BODY = {
    "type": "error",
    "error": {"type": "authentication_error", "message": "invalid admin token"},
}


class GatewayProxyAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
            "must_change_password": False,
        }
        self.run_admin = mock.AsyncMock(return_value=(0, "", "", None))
        self.patches = [
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
            mock.patch.object(main, "GATEWAY_BIN", "fake-gateway"),
            mock.patch.object(main, "REGISTRY_DB", "fake-registry.db"),
            mock.patch.object(main, "_run_admin", new=self.run_admin),
            mock.patch.object(governance, "read_quotas", return_value=[]),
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
            side_effect=lambda timeout=10.0: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    async def test_gateway_auth_failed_returns_503_not_401(self) -> None:
        routes = [
            ("GET", "/api/gateway/status"),
            ("GET", "/api/gateway/version"),
            ("GET", "/api/gateway/schema"),
            ("GET", "/api/gateway/config"),
            ("GET", "/api/presets"),
            ("GET", "/api/gateway/circuits"),
            ("GET", "/api/gateway/routes"),
            ("POST", "/api/endpoints/ep1/probe"),
        ]
        for method, path in routes:
            with self.subTest(path=path):
                def handler(request: httpx.Request) -> httpx.Response:
                    self.assertEqual(request.headers.get("authorization"), "Bearer gw-admin-token")
                    return httpx.Response(401, json=ADMIN_TOKEN_ERROR_BODY)

                with self.gateway_client(handler):
                    response = await self.client.request(method, path)
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json(), {"error": "gateway_auth_failed"})
                self.assertNotIn("invalid admin token", response.text)
                self.assertNotIn("gw-admin-token", response.text)

    async def test_route_preview_gateway_401_returns_gateway_auth_failed(self) -> None:
        with self.gateway_client(lambda request: httpx.Response(401, json=ADMIN_TOKEN_ERROR_BODY)):
            response = await self.client.post("/api/routes/preview", json={"model": "m-alpha"})
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {"error": "gateway_auth_failed"})
        self.assertNotIn("invalid admin token", response.text)

    async def test_sync_spend_gateway_401_returns_gateway_auth_failed(self) -> None:
        with self.gateway_client(lambda request: httpx.Response(401, json=ADMIN_TOKEN_ERROR_BODY)):
            response = await self.client.post("/api/quotas/sync-spend")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {"error": "gateway_auth_failed"})
        self.assertNotIn("invalid admin token", response.text)

    async def test_model_sync_gateway_401_returns_gateway_auth_failed(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json=ADMIN_TOKEN_ERROR_BODY)

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            body, status = model_sync._gateway_call(
                "deepseek",
                gateway_base_url="http://127.0.0.1:18080",
                admin_token="gw-admin-token",
                timeout=5.0,
                client=client,
            )
        self.assertEqual(status, 503)
        self.assertEqual(body, {"error": "gateway_auth_failed"})

    async def test_gateway_auth_failed_reload_records_failed_audit(self) -> None:
        with self.gateway_client(lambda request: httpx.Response(401, json=ADMIN_TOKEN_ERROR_BODY)):
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {"error": "gateway_auth_failed"})
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["reason"], "手动重载")
        self.assertEqual(doc["detail"], "网关管理令牌错误（管理面与网关不一致）")
        self.assertEqual(doc["actor"], "acc-1")
        self.assertTrue(doc["source_ip"])

    async def test_gateway_reload_gateway_401_returns_gateway_auth_failed(self) -> None:
        with self.gateway_client(lambda request: httpx.Response(401, json=ADMIN_TOKEN_ERROR_BODY)):
            result = await main._gateway_reload()
        self.assertEqual(result, {"called": True, "ok": False, "detail": "gateway_auth_failed"})
        self.assertEqual(main._reload_failure_text(result["detail"]), "网关管理令牌错误（管理面与网关不一致）")

    async def test_missing_session_returns_401_without_forward_or_audit(self) -> None:
        with mock.patch.object(main, "_session", return_value=None):
            with mock.patch.object(main, "_gateway_client", side_effect=AssertionError("不应请求网关")):
                version = await self.client.get("/api/gateway/version")
                reloaded = await self.client.post("/api/gateway/reload")
        self.assertEqual(version.status_code, 401, version.text)
        self.assertEqual(version.json(), {"error": "unauthenticated"})
        self.assertEqual(reloaded.status_code, 401, reloaded.text)
        self.assertEqual(reloaded.json(), {"error": "unauthenticated"})
        self.run_admin.assert_not_awaited()

    async def test_admin_surface_disabled_passes_through_and_records_audit(self) -> None:
        disabled_body = {"error": "admin_surface_disabled"}
        with self.gateway_client(lambda request: httpx.Response(404, json=disabled_body)):
            version = await self.client.get("/api/gateway/version")
            reloaded = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
        self.assertEqual(version.status_code, 404, version.text)
        self.assertEqual(version.json(), disabled_body)
        self.assertEqual(reloaded.status_code, 404, reloaded.text)
        self.assertEqual(reloaded.json(), disabled_body)
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["reason"], "手动重载")
        self.assertEqual(doc["detail"], "网关管理接口未开启")

    async def test_admin_token_not_configured_returns_503_and_records_audit(self) -> None:
        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            with mock.patch.object(main, "_gateway_client", side_effect=AssertionError("不应请求网关")):
                response = await self.client.post(
                    "/api/gateway/reload",
                    headers=await confirm_headers(self.client, "reload", "gateway", {}),
                )
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {"error": "admin_token_not_configured"})
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["detail"], "管理面没有配置网关管理令牌")


if __name__ == "__main__":
    unittest.main()
