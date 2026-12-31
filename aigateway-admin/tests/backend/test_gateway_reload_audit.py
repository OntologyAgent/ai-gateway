"""议题 #33：重载失败原因的中文文案（reason_text）进入审计与自动重载结果。"""

from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx

import server.main as main
from tests.backend.confirm_fixture import confirm_headers

REASON_TEXT = "接入点 d1 的地址必须是 https（只有本机回环地址允许 http）"
REASON_EN = (
    "GATEWAY_REGISTRY_SQLITE_PATH has a endpoint d1 whose base_url must be https "
    "(plain http is only allowed on a loopback host)"
)
EMPTY_CONFIRM_REASON = (
    "这次重载会把启用接入点从 2 个变成 0 个，所有模型请求会退到单上游兜底。"
    "需在请求里带 confirm_empty_endpoints=true 确认，网关仍在用旧快照。"
)
EMPTY_CONFIRM_409 = {
    "error": "empty_endpoints_confirmation_required",
    "reason": "endpoints_would_be_empty",
    "reason_text": EMPTY_CONFIRM_REASON,
    "kept_endpoint_count": 2,
    "kept_content_hash": "abc",
    "next_endpoint_count": 0,
}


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
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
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
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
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
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
        self.assertEqual(response.status_code, 500, response.text)
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["detail"], "旧版网关只有英文原因")

    async def test_manual_reload_forwards_confirm_body_and_returns_cleared_success(self) -> None:
        captured: dict[str, str] = {}
        captured_content: list[bytes] = []
        gateway_body = {
            "reloaded": True,
            "endpoint_count": 0,
            "content_hash": "abc",
            "loaded_at": "2026-12-29T10:00:00Z",
            "group_count": 0,
            "endpoints_cleared": True,
        }

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["method"] = request.method
            captured_content.append(request.content)
            captured["content_type"] = request.headers.get("content-type") or ""
            return httpx.Response(200, json=gateway_body)

        with self.gateway_client(handler):
            response = await self.client.post(
                "/api/gateway/reload",
                json={"confirm_empty_endpoints": True},
                headers=await confirm_headers(
                    self.client, "reload", "gateway", {"confirm_empty_endpoints": True},
                ),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), gateway_body, "确认字段与 endpoints_cleared 原样透传")
        self.assertEqual(captured["url"], "http://127.0.0.1:18080/admin/reload")
        self.assertEqual(captured["method"], "POST")
        self.assertTrue(captured_content and captured_content[0], "管理面必须把确认请求体原样转给网关")
        self.assertEqual(json.loads(captured_content[0]), {"confirm_empty_endpoints": True})
        self.assertEqual(captured["content_type"], "application/json")
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "ok")
        self.assertEqual(doc["detail"], "已加载 0 个接入点")

    async def test_manual_reload_forwards_invalid_body_and_returns_422_verbatim(self) -> None:
        captured: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request.content)
            return httpx.Response(422, json={"error": "invalid_request"})

        with self.gateway_client(handler):
            response = await self.client.post(
                "/api/gateway/reload",
                content=b"[]",
                headers={
                    "content-type": "application/json",
                    **await confirm_headers(self.client, "reload", "gateway", {}),
                },
            )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json(), {"error": "invalid_request"})
        self.assertEqual(captured, [b"[]"], "非法请求体也必须原样转给网关，由网关返回 422")
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["detail"], "invalid_request")

    async def test_manual_reload_409_records_failed_audit_and_returns_confirmation_body(self) -> None:
        captured: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request.content)
            return httpx.Response(409, json=EMPTY_CONFIRM_409)

        with self.gateway_client(handler):
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json(), EMPTY_CONFIRM_409)
        self.assertEqual(captured, [b""], "手动重载不带请求体时不发确认字段")
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "failed")
        self.assertEqual(doc["detail"], EMPTY_CONFIRM_REASON)

    async def test_auto_reload_409_reports_failure_and_never_sends_confirmation(self) -> None:
        captured: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request.content)
            return httpx.Response(409, json=EMPTY_CONFIRM_409)

        with self.gateway_client(handler):
            result = await main._gateway_reload()
        self.assertEqual(result, {"called": True, "ok": False, "detail": EMPTY_CONFIRM_REASON})
        self.assertEqual(captured, [b""], "自动重载绝不替人带确认字段")

    async def test_legacy_gateway_success_without_endpoints_cleared_is_compatible(self) -> None:
        gateway_body = {
            "reloaded": True,
            "endpoint_count": 0,
            "content_hash": "abc",
            "loaded_at": "2026-12-29T10:00:00Z",
            "group_count": 0,
        }
        with self.gateway_client(lambda request: httpx.Response(200, json=gateway_body)):
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), gateway_body, "旧网关没有 endpoints_cleared 时响应原样保留")
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["outcome"], "ok")
        self.assertEqual(doc["detail"], "已加载 0 个接入点")


    async def test_reload_success_passes_through_skipped_endpoints_fields(self) -> None:
        """#190：管理面代理代码不改，网关新增字段原样透传，旧字段与审计口径不变。"""
        gateway_body = {
            "reloaded": True,
            "endpoint_count": 4,
            "content_hash": "abc",
            "loaded_at": "2026-12-27T10:00:00Z",
            "group_count": 2,
            "loaded_endpoint_count": 3,
            "skipped_endpoints": [
                {
                    "endpoint_id": "d2",
                    "reason": "credential_env_missing",
                    "reason_text": "接入点 d2 的凭证环境变量 KEY_D2 没设或为空：已跳过",
                }
            ],
        }
        with self.gateway_client(lambda request: httpx.Response(200, json=gateway_body)):
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), gateway_body, "新字段随响应体原样透传，旧字段不动")
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["kind"], "reload")
        self.assertEqual(doc["outcome"], "ok")
        self.assertEqual(doc["detail"], "已加载 4 个接入点", "审计仍按 endpoint_count 记加载条数")
        self.assertNotIn("sk-", response.text)

    async def test_reload_success_from_old_gateway_without_skipped_fields_passes_through(self) -> None:
        """#190：旧网关响应缺两个字段时不伪造，原样透传，按无跳过处理。"""
        gateway_body = {
            "reloaded": True,
            "endpoint_count": 2,
            "content_hash": "abc",
            "loaded_at": "2026-12-27T10:00:00Z",
            "group_count": 1,
        }
        with self.gateway_client(lambda request: httpx.Response(200, json=gateway_body)):
            response = await self.client.post(
                "/api/gateway/reload",
                headers=await confirm_headers(self.client, "reload", "gateway", {}),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), gateway_body)
        self.assertNotIn("loaded_endpoint_count", response.json())
        self.assertNotIn("skipped_endpoints", response.json())
        doc = self.run_admin.await_args.args[0]
        self.assertEqual(doc["outcome"], "ok")
        self.assertEqual(doc["detail"], "已加载 2 个接入点")


if __name__ == "__main__":
    unittest.main()
