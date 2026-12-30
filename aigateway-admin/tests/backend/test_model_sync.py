"""V1.1 阶段 6 / M2.5：已有接入方同步上游模型清单（检测差异）后端单测。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import main
from server.auth import permissions
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.system import model_sync


def _registry(path: Path, *, provider_type: str | None = "deepseek") -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT,
            enabled INTEGER NOT NULL DEFAULT 1, type TEXT
        );
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
            upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER
        );
        """
    )
    conn.execute(
        "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1, ?)",
        (provider_type,),
    )
    rows = [
        ("deepseek-deepseek-v4-pro-anthropic", "deepseek", "deepseek-v4-pro", "anthropic_messages", "deepseek-v4-pro", "https://api.deepseek.com/anthropic", 100),
        ("deepseek-legacy-chat", "deepseek", "legacy", "openai_chat", "legacy-up", "https://api.deepseek.com", 20),
        ("deepseek-deepseek-flash-chat", "deepseek", "other-model", "openai_chat", "other-up", "https://api.deepseek.com", 10),
    ]
    for endpoint_id, provider_id, model_name, fmt, upstream, base, priority in rows:
        conn.execute(
            "INSERT INTO endpoints VALUES (?,?,?,?,?,?,'chat',?,1)",
            (endpoint_id, provider_id, model_name, fmt, upstream, base, priority),
        )
    conn.commit()
    conn.close()


def _preset() -> dict:
    return {
        "preset_id": "deepseek",
        "name": "DeepSeek",
        "protocols": ["anthropic_messages", "openai_chat"],
        "base_urls": {
            "anthropic_messages": "https://api.deepseek.com/anthropic",
            "openai_chat": "https://api.deepseek.com",
        },
        "default_models": [
            {
                "client": "deepseek-flash",
                "upstream": "deepseek-flash",
                "context_window": 1048576,
                "max_output_tokens": 393216,
                "input_modalities": ["text", "image"],
                "effort_levels": ["low", "high"],
                "effort_default": "high",
            },
            {
                "client": "alias-client",
                "upstream": "up-remote-1",
                "context_window": 64000,
            },
        ],
    }


class BuildDiffTests(unittest.TestCase):
    def test_diff_classifies_existing_new_conflict_and_local_only(self):
        provider = {"id": "deepseek", "type": "deepseek"}
        endpoints = [
            {
                "id": "deepseek-deepseek-v4-pro-anthropic",
                "provider_id": "deepseek",
                "model_name": "deepseek-v4-pro",
                "upstream_model": "deepseek-v4-pro",
                "native_format": "anthropic_messages",
            },
            {
                "id": "deepseek-alias-client-anthropic",
                "provider_id": "deepseek",
                "model_name": "alias-client",
                "upstream_model": "up-remote-1",
                "native_format": "anthropic_messages",
            },
            {
                "id": "deepseek-legacy-chat",
                "provider_id": "deepseek",
                "model_name": "legacy",
                "upstream_model": "legacy-up",
                "native_format": "openai_chat",
            },
            {
                "id": "deepseek-deepseek-flash-chat",
                "provider_id": "deepseek",
                "model_name": "other-model",
                "upstream_model": "other-up",
                "native_format": "openai_chat",
            },
        ]
        remote = [
            {"id": "deepseek-v4-pro", "name": ""},
            {"id": "deepseek-flash", "name": "Flash"},
            {"id": "up-remote-1", "name": ""},
            {"id": "deepseek-v4-pro", "name": "duplicate"},
            {"id": "m-new", "name": "New Model"},
        ]
        diff = model_sync.build_diff(provider, _preset(), endpoints, remote)
        self.assertEqual(diff["remote_count"], 4)
        self.assertEqual(diff["existing_count"], 2)
        self.assertEqual(diff["new_count"], 2)
        self.assertEqual(diff["local_only_count"], 2)
        self.assertEqual([item["id"] for item in diff["existing_models"]], ["deepseek-v4-pro", "up-remote-1"])
        self.assertEqual(diff["existing_models"][1]["endpoint_ids"], ["deepseek-alias-client-anthropic"])
        self.assertEqual(
            [(item["model_name"], item["upstream_model"]) for item in diff["local_only_models"]],
            [("legacy", "legacy-up"), ("other-model", "other-up")],
        )

        flash = next(item for item in diff["new_models"] if item["id"] == "deepseek-flash")
        self.assertFalse(flash["selectable"])
        self.assertTrue(flash["lines"][0]["conflict"] is False)
        self.assertEqual(flash["lines"][0]["op"]["model_name"], "deepseek-flash")
        self.assertEqual(flash["lines"][0]["op"]["context_window"], 1048576)
        self.assertEqual(flash["lines"][0]["op"]["input_modalities"], ["text", "image"])
        self.assertEqual(flash["lines"][0]["op"]["effort_default"], "high")
        self.assertEqual(flash["lines"][1]["conflict_reason"], "endpoint_id_exists")
        self.assertNotIn("op", flash["lines"][1])

        plain = next(item for item in diff["new_models"] if item["id"] == "m-new")
        self.assertTrue(plain["selectable"])
        self.assertEqual([line["endpoint_id"] for line in plain["lines"]], [
            "deepseek-m-new-anthropic",
            "deepseek-m-new-chat",
        ])
        # 冲突行不占优先级序号；前面的 deepseek-flash 有效行占了 100
        self.assertEqual(flash["lines"][0]["op"]["priority"], 100)
        self.assertEqual([line["op"]["priority"] for line in plain["lines"]], [99, 98])

    def test_missing_protocol_base_url_blocks_model(self):
        preset = {
            "preset_id": "deepseek",
            "protocols": ["openai_chat"],
            "base_urls": {"openai_chat": "https://"},
            "default_models": [],
        }
        diff = model_sync.build_diff({"id": "p", "type": "deepseek"}, preset, [], [{"id": "m", "name": ""}])
        model = diff["new_models"][0]
        self.assertFalse(model["selectable"])
        self.assertEqual(model["lines"][0]["conflict_reason"], "base_url_missing")


class DetectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self.tmp.name) / "reg.db"
        _registry(self.registry)
        self.ok_body = {
            "provider_id": "deepseek",
            "preset": _preset(),
            "models": [
                {"id": "deepseek-v4-pro", "name": ""},
                {"id": "deepseek-flash", "name": ""},
                {"id": "up-remote-1", "name": ""},
            ],
            "sampled_at": "2026-12-22T00:00:00Z",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_gateway_failure_codes_pass_through(self):
        cases = [
            ({"error": "credential_unavailable"}, 409),
            ({"error": "models_http_error", "status": 401}, 502),
        ]
        for body, status in cases:
            with mock.patch.object(model_sync, "_gateway_call", return_value=(body, status)):
                code, result = model_sync.detect_for_provider(
                    "deepseek",
                    registry_db=str(self.registry),
                    gateway_base_url="http://127.0.0.1:9",
                    admin_token="token",
                )
            self.assertEqual(code, status)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], body["error"])
            if body["error"] == "models_http_error":
                self.assertEqual(result["status"], 401)

    def test_detect_success_and_invalid_payload(self):
        with mock.patch.object(model_sync, "_gateway_call", return_value=(self.ok_body, None)):
            code, result = model_sync.detect_for_provider(
                "deepseek",
                registry_db=str(self.registry),
                gateway_base_url="http://127.0.0.1:9",
                admin_token="token",
            )
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(result["new_count"], 2)
        self.assertIn("deepseek-flash", [item["id"] for item in result["new_models"]])

        for bad in ({"provider_id": "deepseek", "preset": {}, "models": "bad"}, {"provider_id": "other", "preset": {}, "models": []}):
            with mock.patch.object(model_sync, "_gateway_call", return_value=(bad, None)):
                code, result = model_sync.detect_for_provider(
                    "deepseek",
                    registry_db=str(self.registry),
                    gateway_base_url="http://127.0.0.1:9",
                    admin_token="token",
                )
            self.assertEqual(code, 502)
            self.assertEqual(result["error"], "gateway_invalid_json")

    def test_local_validation_short_circuits_gateway(self):
        with mock.patch.object(model_sync, "_gateway_call") as gateway:
            code, result = model_sync.detect_for_provider(
                "BAD ID", registry_db=str(self.registry), gateway_base_url="", admin_token=""
            )
            self.assertEqual((code, result["error"]), (422, "invalid_provider_id"))
            code, result = model_sync.detect_for_provider(
                "absent", registry_db=str(self.registry), gateway_base_url="", admin_token=""
            )
            self.assertEqual((code, result["error"]), (404, "provider_not_found"))
            code, result = model_sync.detect_for_provider(
                "deepseek", registry_db=None, gateway_base_url="", admin_token=""
            )
            self.assertEqual((code, result["error"]), (503, "registry_not_configured"))
            gateway.assert_not_called()

        no_type = Path(self.tmp.name) / "no-type.db"
        _registry(no_type, provider_type=None)
        with mock.patch.object(model_sync, "_gateway_call") as gateway:
            code, result = model_sync.detect_for_provider(
                "deepseek", registry_db=str(no_type), gateway_base_url="", admin_token=""
            )
            self.assertEqual((code, result["error"]), (422, "models_url_missing"))
            gateway.assert_not_called()

    def test_gateway_call_missing_token_and_transport_error(self):
        body, status = model_sync._gateway_call(
            "deepseek", gateway_base_url="http://127.0.0.1:9", admin_token="", timeout=1.0
        )
        self.assertEqual((status, body["error"]), (503, "admin_token_not_configured"))

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers["authorization"], "Bearer token")
            self.assertTrue(str(request.url).endswith("/admin/providers/deepseek/models"))
            return httpx.Response(200, json=self.ok_body)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            body, status = model_sync._gateway_call(
                "deepseek",
                gateway_base_url="http://127.0.0.1:9",
                admin_token="token",
                timeout=1.0,
                client=client,
            )
        finally:
            client.close()
        self.assertIsNone(status)
        self.assertEqual(body["models"][0]["id"], "deepseek-v4-pro")


class RouteAndChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self.tmp.name) / "reg.db"
        _registry(self.registry)
        self.ctx = {"account_id": "acc-1", "login_name": "root", "kind": "internal", "session_id": "s1"}
        self.ok_body = {
            "provider_id": "deepseek",
            "preset": _preset(),
            "models": [
                {"id": "deepseek-v4-pro", "name": ""},
                {"id": "deepseek-flash", "name": ""},
            ],
        }
        self.patches = [
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
            mock.patch.object(model_sync, "_gateway_call", return_value=(self.ok_body, None)),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def test_route_detect_and_validation(self):
        response = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["new_models"][0]["id"], "deepseek-flash")
        self.assertEqual(body["new_models"][0]["lines"][0]["op"]["op"], "endpoint.upsert")

        bad = await self.client.post("/api/providers/BAD%20ID/model-sync")
        self.assertEqual(bad.status_code, 422)
        bad_body = bad.json()
        self.assertEqual(bad_body["error"], "form_validation_failed")
        self.assertIn("provider_id", {item["field"] for item in bad_body["errors"]})

        with mock.patch.object(main, "_session", return_value=None):
            unauth = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(unauth.status_code, 401)

    async def test_chat_tool_and_a2ui_and_permissions(self):
        result = chat_tools.dispatch("provider_model_diff", {"provider_id": "deepseek"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["new_count"], 1)
        blocks, diagnostics = chat_a2ui.blocks_for_tool("provider_model_diff", result, "p")
        self.assertEqual(diagnostics, [])
        self.assertEqual([item["component"] for item in blocks], ["Text", "Table", "Table"])
        self.assertIn("deepseek-flash", blocks[1]["rows"][0][0])
        self.assertIn("legacy", blocks[2]["rows"][0][0])
        self.assertEqual(permissions.READ_TOOL_ACTIONS["provider_model_diff"], "probe.run")
        self.assertEqual(permissions.tool_action("provider_model_diff"), "probe.run")


if __name__ == "__main__":
    unittest.main()
