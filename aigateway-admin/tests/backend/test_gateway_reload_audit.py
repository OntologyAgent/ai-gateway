"""议题 #33：重载失败原因的中文文案（reason_text）进入审计与自动重载结果。"""

from __future__ import annotations

import unittest
from unittest import mock

import httpx

import server.main as main

REASON_TEXT = "接入点 d1 的地址必须是 https（只有本机回环地址允许 http）"
REASON_EN = (
    "GATEWAY_REGISTRY_SQLITE_PATH has a endpoint d1 whose base_url must be https "
    "(plain http is only allowed on a loopback host)"
)


class GatewayReloadAuditTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_reload_failure_records_reason_text(self) -> None:
        gateway_body = {
            "error": "registry_reload_failed",
            "reason": REASON_EN,
            "reason_text": REASON_TEXT,
            "kept_endpoint_count": 2,
            "kept_content_hash": "abc",
        }
        with self.gateway_client(lambda request: httpx.Response(500, json=gateway_body)):
            response = await self.client.post("/api/gateway/reload")
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(response.json(), gateway_body, "新字段随响应体透传，原字段不动")
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["detail"], REASON_TEXT)
        self.assertEqual(doc["actor"], "acc-1")

    async def test_auto_reload_uses_reason_text(self) -> None:
        gateway_body = {
            "error": "registry_reload_failed",
            "reason": REASON_EN,
            "reason_text": REASON_TEXT,
        }
        with self.gateway_client(lambda request: httpx.Response(500, json=gateway_body)):
            result = await main._gateway_reload()
        self.assertEqual(result, {"called": True, "ok": False, "detail": REASON_TEXT})

    async def test_reload_success_records_loaded_count(self) -> None:
        gateway_body = {
            "reloaded": True,
            "endpoint_count": 3,
            "content_hash": "abc",
            "loaded_at": "2026-12-27T10:00:00Z",
            "group_count": 2,
        }
        with self.gateway_client(lambda request: httpx.Response(200, json=gateway_body)):
            response = await self.client.post("/api/gateway/reload")
        self.assertEqual(response.status_code, 200, response.text)
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "ok")
        self.assertEqual(doc["detail"], "已加载 3 个接入点")

    async def test_reload_failure_falls_back_to_reason_without_text(self) -> None:
        gateway_body = {
            "error": "registry_reload_failed",
            "reason": "旧版网关只有英文原因",
            "kept_endpoint_count": 2,
        }
        with self.gateway_client(lambda request: httpx.Response(500, json=gateway_body)):
            response = await self.client.post("/api/gateway/reload")
        self.assertEqual(response.status_code, 500, response.text)
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["detail"], "旧版网关只有英文原因")


if __name__ == "__main__":
    unittest.main()
