"""议题 #34：管理面运行配置与自身健康可见性（合并 #34/#41）。

覆盖 AC-1 系统配置只读零泄露、AC-2 公开存活检查与容器探针、AC-3 运行配置项接口转发、
AC-5 未授权拒绝与网关配置读取失败类别提示。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth.permissions import classify_route

ADMIN_DIR = Path(__file__).resolve().parents[2]
ADMIN_TOKEN_SENTINEL = "admin-token-SENTINEL-9f3a7c"
GW_BASE_URL = "http://gw.internal.example:8080"
GW_PUBLIC_URL = "https://gw-public.example.test"


def _session_ctx() -> dict:
    return {
        "account_id": "acc-1",
        "login_name": "root",
        "display_name": "Root",
        "kind": "internal",
        "session_id": "sess-1",
        "must_change_password": False,
    }


class SystemInfoTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ctx = _session_ctx()
        self.patches = [
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
            mock.patch.object(main, "GATEWAY_BASE_URL", GW_BASE_URL),
            mock.patch.object(main, "GATEWAY_PUBLIC_URL", GW_PUBLIC_URL),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN_SENTINEL),
            mock.patch.object(main, "GATEWAY_BIN", str(root / "bin" / "ai-gateway-passthrough")),
            mock.patch.object(main, "ADMIN_DB", str(root / "admin.db")),
            mock.patch.object(main, "REGISTRY_DB", str(root / "gw-reg.db")),
            mock.patch.object(main, "KEYS_DB", str(root / "gw-keys.db")),
            mock.patch.object(main, "USAGE_DB", str(root / "gw-usage.db")),
            mock.patch.object(main, "BACKUP_DIRS", [root / "backups"]),
            mock.patch.object(main, "PLAN_TTL_SECONDS", 900),
            mock.patch.object(main, "COOKIE_SECURE", True),
            mock.patch.object(main, "session_idle_ttl_seconds", return_value=1800),
            mock.patch.object(main, "session_max_ttl_seconds", return_value=43200),
            mock.patch.object(main, "max_sessions_per_account", return_value=5),
        ]
        for patcher in self.patches:
            patcher.start()
        self.root = root
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def gateway_client(self, handler):
        return mock.patch.object(
            main,
            "_gateway_client",
            side_effect=lambda timeout=10.0: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )


class SystemConfigVisibilityTests(SystemInfoTestBase):
    """AC-1：管理面自身配置只读展示，不返回令牌、密钥、密码值。"""

    async def test_system_config_returns_readonly_summary_without_secret_values(self) -> None:
        response = await self.client.get("/api/system/config")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "gateway_base_url",
                "gateway_public_url",
                "gateway_admin_token_configured",
                "admin_db",
                "apply_binary",
                "registry_db",
                "keys_db",
                "usage_db",
                "backup_dirs",
                "session_idle_ttl_seconds",
                "session_max_ttl_seconds",
                "max_sessions_per_account",
                "plan_ttl_seconds",
                "cookie_secure",
            },
        )
        self.assertEqual(body["gateway_base_url"], GW_BASE_URL)
        self.assertIs(body["gateway_admin_token_configured"], True)
        self.assertEqual(
            body["admin_db"],
            {"configured": True, "path": str(self.root / "admin.db")},
        )
        self.assertEqual(
            body["apply_binary"],
            {"configured": True, "path": str(self.root / "bin" / "ai-gateway-passthrough")},
        )
        self.assertEqual(
            body["registry_db"],
            {"configured": True, "path": str(self.root / "gw-reg.db")},
        )
        self.assertEqual(
            body["keys_db"],
            {"configured": True, "path": str(self.root / "gw-keys.db")},
        )
        self.assertEqual(
            body["usage_db"],
            {"configured": True, "path": str(self.root / "gw-usage.db")},
        )
        self.assertEqual(body["backup_dirs"], [str(self.root / "backups")])
        self.assertEqual(body["session_idle_ttl_seconds"], 1800)
        self.assertEqual(body["session_max_ttl_seconds"], 43200)
        self.assertEqual(body["max_sessions_per_account"], 5)
        self.assertEqual(body["plan_ttl_seconds"], 900)
        self.assertIs(body["cookie_secure"], True)
        for key in ("admin_db", "apply_binary", "registry_db", "keys_db", "usage_db"):
            self.assertEqual(set(body[key]), {"configured", "path"}, key)
        self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text)
        self.assertNotIn('"token"', response.text)
        self.assertNotIn("password", response.text)

    async def test_system_config_reports_unconfigured_management_db(self) -> None:
        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""), mock.patch.object(
            main, "ADMIN_DB", ""
        ):
            response = await self.client.get("/api/system/config")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body["gateway_admin_token_configured"], False)
        self.assertEqual(body["admin_db"], {"configured": False, "path": None})
        self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text)

    async def test_system_config_has_no_write_method(self) -> None:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                response = await self.client.request(method, "/api/system/config")
                self.assertIn(response.status_code, (403, 405), response.text)
                self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text)
                self.assertNotIn(GW_BASE_URL, response.text)

    async def test_system_backups_lists_backup_directory_readonly(self) -> None:
        backup_dir = self.root / "backups"
        backup_dir.mkdir()
        response = await self.client.get("/api/system/backups")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            body["dirs"],
            [{"path": str(backup_dir), "exists": True, "readable": True, "error": None}],
        )
        self.assertEqual(body["bundles"], [])


class PublicHealthTests(SystemInfoTestBase):
    """AC-2：公开存活检查无需登录、字段完整、不含敏感值，容器探针复用同一路径。"""

    async def test_health_is_public_and_returns_exact_basic_status_without_secrets(self) -> None:
        with mock.patch.object(main, "_session", return_value=None), mock.patch.object(
            main, "_get_auth_store", return_value=object()
        ):
            response = await self.client.get("/api/health")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "ok",
                "gateway",
                "gateway_token_configured",
                "admin_db_ready",
                "session_idle_ttl_seconds",
                "session_max_ttl_seconds",
                "max_sessions_per_account",
            },
        )
        self.assertIs(body["ok"], True)
        self.assertEqual(body["gateway"], GW_BASE_URL)
        self.assertIs(body["gateway_token_configured"], True)
        self.assertIs(body["admin_db_ready"], True)
        self.assertEqual(body["session_idle_ttl_seconds"], 1800)
        self.assertEqual(body["session_max_ttl_seconds"], 43200)
        self.assertEqual(body["max_sessions_per_account"], 5)
        self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text)
        self.assertNotIn("password", response.text)

        with mock.patch.object(main, "_session", return_value=None), mock.patch.object(
            main, "_get_auth_store", return_value=None
        ), mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            unready = await self.client.get("/api/health")
        self.assertEqual(unready.status_code, 200, unready.text)
        self.assertIs(unready.json()["admin_db_ready"], False)
        self.assertIs(unready.json()["gateway_token_configured"], False)

    async def test_container_healthcheck_reuses_public_health_endpoint(self) -> None:
        dockerfile = (ADMIN_DIR / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(
            dockerfile,
            r"HEALTHCHECK[\s\S]*?urlopen\('http://127\.0\.0\.1:8788/api/health'\)",
        )
        compose = (ADMIN_DIR.parent / "compose.test.yaml").read_text(encoding="utf-8")
        self.assertNotIn("healthcheck:", compose)

    async def test_route_permissions_for_health_and_system_config(self) -> None:
        self.assertEqual(classify_route("GET", "/api/health"), ("public", None))
        self.assertEqual(classify_route("GET", "/api/system/config"), ("action", "system.read"))
        self.assertEqual(classify_route("GET", "/api/gateway/config"), ("action", "system.read"))
        self.assertIsNone(classify_route("POST", "/api/system/config"))


class GatewayConfigProxyTests(SystemInfoTestBase):
    """AC-3 接口侧与 AC-5：运行配置项转发、未授权拒绝、读取失败类别提示零泄露。"""

    async def test_gateway_config_proxy_forwards_readonly_items_without_values(self) -> None:
        upstream_body = {
            "items": [
                {
                    "name": "GATEWAY_TOKEN",
                    "description": "客户端调用网关用的静态令牌",
                    "required": True,
                    "secret": True,
                    "configured": True,
                },
                {
                    "name": "GATEWAY_CORS_ORIGINS",
                    "description": "允许浏览器直连网关的来源白名单（逗号分隔的 scheme://host[:port]）；不设则关闭 CORS",
                    "required": False,
                    "secret": False,
                    "configured": False,
                },
            ],
            "credential_refs": [{"name": "DEEPSEEK_API_KEY", "configured": True}],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "http://gw.internal.example:8080/admin/config")
            self.assertEqual(request.headers.get("authorization"), f"Bearer {ADMIN_TOKEN_SENTINEL}")
            return httpx.Response(200, json=upstream_body)

        with self.gateway_client(handler):
            response = await self.client.get("/api/gateway/config")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), upstream_body)
        self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text)

    async def test_gateway_config_requires_login_and_system_read(self) -> None:
        with mock.patch.object(main, "_session", return_value=None):
            with mock.patch.object(main, "_gateway_client", side_effect=AssertionError("不应请求网关")):
                system_config = await self.client.get("/api/system/config")
                gateway_config = await self.client.get("/api/gateway/config")
        for response in (system_config, gateway_config):
            self.assertEqual(response.status_code, 401, response.text)
            self.assertEqual(response.json(), {"error": "unauthenticated"})
            self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text)
            self.assertNotIn(GW_BASE_URL, response.text)

        with mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "internal_member"):
            with mock.patch.object(main, "_gateway_client", side_effect=AssertionError("不应请求网关")):
                system_config = await self.client.get("/api/system/config")
                gateway_config = await self.client.get("/api/gateway/config")
        for response in (system_config, gateway_config):
            self.assertEqual(response.status_code, 403, response.text)
            body = response.json()
            self.assertEqual(body["error"], "forbidden")
            self.assertEqual(body["action"], "system.read")
            self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text)
            self.assertNotIn(GW_BASE_URL, response.text)

    async def test_gateway_config_read_failure_gives_category_without_leaking_secrets(self) -> None:
        secret = "upstream-secret-SENTINEL-7b2e"

        def boom(timeout=10.0):
            raise httpx.ConnectError(f"connect failed with Bearer {secret}")

        with mock.patch.object(main, "_gateway_client", side_effect=boom):
            unreachable = await self.client.get("/api/gateway/config")
        self.assertEqual(unreachable.status_code, 502, unreachable.text)
        self.assertEqual(
            unreachable.json(), {"error": "gateway_unreachable", "detail": "ConnectError"}
        )
        self.assertNotIn(secret, unreachable.text)
        self.assertNotIn("Bearer", unreachable.text)
        self.assertNotIn("Traceback", unreachable.text)

        def raw_error(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                500,
                content=f"<html>upstream response {secret} Traceback</html>".encode(),
                headers={"content-type": "text/html"},
            )

        with self.gateway_client(raw_error):
            invalid_json = await self.client.get("/api/gateway/config")
        self.assertEqual(invalid_json.status_code, 500, invalid_json.text)
        self.assertEqual(
            invalid_json.json(), {"error": "gateway_invalid_json", "status": 500}
        )
        self.assertNotIn(secret, invalid_json.text)
        self.assertNotIn("Traceback", invalid_json.text)

        def gateway_401(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={
                    "type": "error",
                    "error": {"type": "authentication_error", "message": f"invalid admin token {secret}"},
                },
            )

        with self.gateway_client(gateway_401):
            auth_failed = await self.client.get("/api/gateway/config")
        self.assertEqual(auth_failed.status_code, 503, auth_failed.text)
        self.assertEqual(auth_failed.json(), {"error": "gateway_auth_failed"})
        self.assertNotIn(secret, auth_failed.text)
        self.assertNotIn("invalid admin token", auth_failed.text)
        self.assertNotIn(ADMIN_TOKEN_SENTINEL, auth_failed.text)

        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            with mock.patch.object(main, "_gateway_client", side_effect=AssertionError("不应请求网关")):
                disabled = await self.client.get("/api/gateway/config")
        self.assertEqual(disabled.status_code, 503, disabled.text)
        self.assertEqual(disabled.json(), {"error": "admin_token_not_configured"})


if __name__ == "__main__":
    unittest.main()
