"""议题 #72：已有接入方上游模型清单检测与同步（验收）。

对应 Issue #72 AC-1 至 AC-3，只写测试与模拟(Mock)，不改实现：
- AC-1：页面接口与 ChatUI 只读工具共用 model_sync.detect_for_provider，差异摘要一致；
  检测只读登记库与上游列表，不写库、不重载、不泄露凭证；
- AC-2：勾选新增只生成所选模型的 endpoint.upsert，经既有 /api/change/plan → apply
  确认、审计与重载；取消（只预览不应用）零变化；
- AC-3：检测需要 probe.run、应用需要 config.write，无权限两线分别被拒且零变化；
  不支持或上游失败给出稳定错误码与明确原因，不生成变更、不改本地线路。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import model_sync

ADMIN_ROOT = Path(__file__).resolve().parents[2]
CREDENTIAL_REF_SENTINEL = "CREDENTIAL_REF_SENTINEL_72"
ADMIN_TOKEN_SENTINEL = "ADMIN_TOKEN_SENTINEL_72"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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
                "client": "m-new",
                "upstream": "m-new",
                "context_window": 64000,
                "max_output_tokens": 4096,
                "input_modalities": ["text", "image"],
                "effort_levels": ["low", "high"],
                "effort_default": "high",
            },
            {
                "client": "m-other",
                "upstream": "m-other",
                "context_window": 32000,
            },
        ],
    }


def _make_registry(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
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
        "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES ('deepseek', 'DeepSeek', ?, 1, 'deepseek')",
        (CREDENTIAL_REF_SENTINEL,),
    )
    conn.execute(
        "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES ('no-type', '未配置模板', 'X', 1, NULL)"
    )
    rows = [
        (
            "deepseek-deepseek-v4-pro-anthropic",
            "deepseek",
            "deepseek-v4-pro",
            "anthropic_messages",
            "deepseek-v4-pro",
            "https://api.deepseek.com/anthropic",
            100,
        ),
        (
            "deepseek-legacy-chat",
            "deepseek",
            "legacy",
            "openai_chat",
            "legacy-up",
            "https://api.deepseek.com",
            20,
        ),
    ]
    for endpoint_id, provider_id, model_name, fmt, upstream, base, priority in rows:
        conn.execute(
            "INSERT INTO endpoints VALUES (?,?,?,?,?,?,'chat',?,1)",
            (endpoint_id, provider_id, model_name, fmt, upstream, base, priority),
        )
    conn.commit()
    conn.close()


class ModelSyncAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.registry = root / "reg.db"
        self.admin_db = root / "admin.db"
        self.keys_db = root / "keys.db"
        self.usage_db = root / "usage.db"
        _make_registry(self.registry)
        sqlite3.connect(self.admin_db).close()
        conn = sqlite3.connect(self.keys_db)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage_db)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,"
            " virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER,"
            " failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,"
            " not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.ok_body = {
            "provider_id": "deepseek",
            "preset": _preset(),
            "models": [
                {"id": "deepseek-v4-pro", "name": ""},
                {"id": "m-new", "name": "New Model"},
                {"id": "m-other", "name": "Other Model"},
            ],
            "sampled_at": "2026-12-31T00:00:00Z",
        }
        self.run_admin_calls: list[tuple[dict, bool]] = []
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 2}
        )
        self.record_reload = mock.AsyncMock()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin_db)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys_db)),
            mock.patch.object(main, "USAGE_DB", str(self.usage_db)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN_SENTINEL),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_run_admin", side_effect=self._fake_run_admin),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def _fake_run_admin(self, doc: dict, plan_only: bool):
        self.run_admin_calls.append((doc, plan_only))
        changes = []
        for op in doc.get("ops", []):
            if not isinstance(op, dict):
                continue
            changes.append(
                {
                    "op": op.get("op"),
                    "id": op.get("id"),
                    "before": {},
                    "after": {
                        key: op[key]
                        for key in (
                            "model_name",
                            "native_format",
                            "priority",
                            "enabled",
                            "model_kind",
                            "upstream_model",
                            "base_url",
                        )
                        if key in op
                    },
                }
            )
        report = {"ok": True, "changes": changes, "reload_required": True}
        return 0, report, None, None

    def _selected_ops(self, diff: dict, selected: set[str]) -> list[dict]:
        ops: list[dict] = []
        for model in diff["new_models"]:
            if model["id"] not in selected or not model["selectable"]:
                continue
            for line in model["lines"]:
                if not line["conflict"] and line.get("op"):
                    ops.append(line["op"])
        return ops

    async def _detect(self) -> dict:
        with mock.patch.object(model_sync, "_gateway_call", return_value=(self.ok_body, None)):
            response = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"], body)
        return body

    async def test_ac1_route_and_chat_tool_share_same_diff_summary(self) -> None:
        with mock.patch.object(model_sync, "_gateway_call", return_value=(self.ok_body, None)) as gateway:
            response = await self.client.post("/api/providers/deepseek/model-sync")
            self.assertEqual(response.status_code, 200, response.text)
            route_body = response.json()
            tool_body = chat_tools.dispatch("provider_model_diff", {"provider_id": "deepseek"})
        self.assertEqual(gateway.call_count, 2, "页面接口与对话工具各检测一次")
        self.assertTrue(route_body["ok"], route_body)
        self.assertTrue(tool_body["ok"], tool_body)

        summary_keys = ("remote_count", "existing_count", "new_count", "local_only_count")
        self.assertEqual(
            {key: route_body[key] for key in summary_keys},
            {"remote_count": 3, "existing_count": 1, "new_count": 2, "local_only_count": 1},
        )
        self.assertEqual({key: tool_body[key] for key in summary_keys}, {key: route_body[key] for key in summary_keys})
        for key in ("remote_models", "existing_models", "new_models", "local_only_models"):
            self.assertEqual(tool_body[key], route_body[key], "两线差异明细必须一致：" + key)
        self.assertEqual([item["id"] for item in route_body["existing_models"]], ["deepseek-v4-pro"])
        self.assertEqual(route_body["existing_models"][0]["endpoint_ids"], ["deepseek-deepseek-v4-pro-anthropic"])
        self.assertEqual(
            [(item["model_name"], item["upstream_model"]) for item in route_body["local_only_models"]],
            [("legacy", "legacy-up")],
        )
        self.assertEqual([item["id"] for item in route_body["new_models"]], ["m-new", "m-other"])
        self.assertTrue(all(item["selectable"] for item in route_body["new_models"]))

        blocks, diagnostics = chat_a2ui.blocks_for_tool("provider_model_diff", tool_body, "p")
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Text")
        self.assertIn("上游返回 3 个模型：已登记 1 个，可新增 2 个，仅本地有 1 个。", blocks[0]["text"])
        self.assertIn("仅本地有的模型不会自动停用或删除。", blocks[0]["text"])
        self.assertEqual(blocks[1]["columns"][0], "上游模型")
        self.assertEqual([row[0] for row in blocks[1]["rows"]], ["m-new", "m-other"])
        self.assertIn("legacy-up", str(blocks[2]["rows"]))

    async def test_ac1_detect_is_readonly_no_db_write_no_reload_no_secret_leak(self) -> None:
        registry_before = _sha256(self.registry)
        admin_before = _sha256(self.admin_db)
        with mock.patch.object(model_sync, "_gateway_call", return_value=(self.ok_body, None)):
            route = await self.client.post("/api/providers/deepseek/model-sync")
            tool = chat_tools.dispatch("provider_model_diff", {"provider_id": "deepseek"})
        self.assertEqual(route.status_code, 200, route.text)
        self.assertTrue(route.json()["ok"])
        self.assertTrue(tool["ok"])
        self.assertEqual(_sha256(self.registry), registry_before, "检测不得修改登记库")
        self.assertEqual(_sha256(self.admin_db), admin_before, "检测不得写入管理库或审计")
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self.run_admin_calls, [], "检测不得调用变更计划或应用")
        self.assertEqual(main._plans, {}, "检测不得生成变更计划")
        for payload in (route.text, str(tool)):
            self.assertNotIn(CREDENTIAL_REF_SENTINEL, payload, "不得回显接入方凭证引用")
            self.assertNotIn(ADMIN_TOKEN_SENTINEL, payload, "不得回显网关管理令牌")

    async def test_ac2_selected_model_plan_apply_uses_only_selected_ops_and_reloads(self) -> None:
        diff = await self._detect()
        selected_ops = self._selected_ops(diff, {"m-new"})
        self.assertEqual(len(selected_ops), 2, "只选 m-new 时生成它的两条协议线路")
        self.assertTrue(all(op["op"] == "endpoint.upsert" for op in selected_ops))
        self.assertTrue(all(op["enabled"] is True for op in selected_ops), "新增线路必须启用")
        self.assertTrue(all(op["model_kind"] == "chat" for op in selected_ops))
        self.assertTrue(all(op["model_name"] == "m-new" and op["upstream_model"] == "m-new" for op in selected_ops))
        self.assertTrue(all(op["provider_id"] == "deepseek" for op in selected_ops))
        first = selected_ops[0]
        self.assertEqual(first["context_window"], 64000)
        self.assertEqual(first["max_output_tokens"], 4096)
        self.assertEqual(first["input_modalities"], ["text", "image"])
        self.assertEqual(first["effort_levels"], ["low", "high"])
        self.assertEqual(first["effort_default"], "high")
        self.assertEqual([op["native_format"] for op in selected_ops], ["anthropic_messages", "openai_chat"])
        self.assertEqual([op["priority"] for op in selected_ops], [100, 99])
        serialized_ids = {op["id"] for op in selected_ops}
        self.assertFalse(any("m-other" in endpoint_id for endpoint_id in serialized_ids), "未勾选模型不得生成改动")
        self.assertFalse(
            any(op.get("op") in ("endpoint.disable", "endpoint.delete") for op in selected_ops),
            "不得生成停用或删除本地线路的操作",
        )
        self.assertNotIn("deepseek-legacy-chat", str(selected_ops), "仅本地线路不得被改动")

        registry_before = _sha256(self.registry)
        plan = await self.client.post(
            "/api/change/plan", json={"ops": selected_ops, "reason": "同步 DeepSeek 新增模型 m-new"}
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        planned = plan.json()
        self.assertTrue(planned["report"]["ok"], planned)
        self.assertEqual([change["op"] for change in planned["report"]["changes"]], ["endpoint.upsert", "endpoint.upsert"])
        self.assertEqual(planned["impact"]["model_groups"], ["m-new"])
        self.assertTrue(planned["impact"]["available"])
        self.assertIs(planned["report"]["reload_required"], True)
        token = planned["change_token"]
        self.assertTrue(token, "确认卡三项齐备应签发 change_token")
        self.assertEqual([call[1] for call in self.run_admin_calls], [True], "预览只跑 plan")
        self.assertEqual(self.run_admin_calls[0][0]["ops"], selected_ops)
        self.assertEqual(_sha256(self.registry), registry_before, "预览不写登记库")
        self.gateway_reload.assert_not_awaited()

        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["reload"], {"called": True, "ok": True, "detail": None, "endpoint_count": 2})
        self.assertEqual([call[1] for call in self.run_admin_calls], [True, False])
        self.assertEqual(self.run_admin_calls[1][0]["ops"], selected_ops, "应用只提交勾选模型的操作")
        self.assertNotIn("m-other", str(self.run_admin_calls[1][0]["ops"]))
        self.gateway_reload.assert_awaited_once()
        self.record_reload.assert_awaited_once()
        self.assertEqual(self.record_reload.await_args.args[2], result["change_id"])
        self.assertNotIn(token, main._plans)

    async def test_ac2_cancel_after_preview_makes_no_change(self) -> None:
        diff = await self._detect()
        selected_ops = self._selected_ops(diff, {"m-other"})
        self.assertEqual(len(selected_ops), 2)
        registry_before = _sha256(self.registry)
        admin_before = _sha256(self.admin_db)
        plan = await self.client.post(
            "/api/change/plan", json={"ops": selected_ops, "reason": "同步模型后取消"}
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        # 取消：只预览不调用 apply。
        self.assertEqual([call[1] for call in self.run_admin_calls], [True], "取消不得调用应用")
        self.assertEqual(_sha256(self.registry), registry_before, "取消不新增线路")
        self.assertEqual(_sha256(self.admin_db), admin_before, "取消不改审计")
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertIn(token, main._plans, "未应用的预览计划只留在内存，不落库")
        self.assertEqual(len(self.run_admin_calls), 1)

    async def test_ac3_detection_permission_probe_run_denied_on_page_and_chat(self) -> None:
        registry_before = _sha256(self.registry)
        with mock.patch.object(model_sync, "_gateway_call", return_value=(self.ok_body, None)) as gateway:
            for role in ("cost_admin", "internal_readonly"):
                with self.subTest(role=role), mock.patch.object(main, "_role_of", return_value=role):
                    response = await self.client.post("/api/providers/deepseek/model-sync")
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertEqual(response.json()["error"], "forbidden")
                    self.assertEqual(response.json()["action"], "probe.run")
                    self.assertFalse(chat_routes._tool_allowed(role, "provider_model_diff", {"provider_id": "deepseek"}))
                    self.assertFalse(chat_routes._tool_allowed(role, "propose_model_sync", {"provider_id": "deepseek"}))
                    tool = chat_routes.run_tool("provider_model_diff", {"provider_id": "deepseek"}, role=role)
                    self.assertFalse(tool["ok"])
                    self.assertIn("权限", tool["error"])
                    propose = chat_routes.run_tool("propose_model_sync", {"provider_id": "deepseek"}, role=role)
                    self.assertFalse(propose["ok"])
                    self.assertIn("权限", propose["error"])
                    schemas = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
                    self.assertNotIn("provider_model_diff", schemas)
                    self.assertNotIn("propose_model_sync", schemas)
        gateway.assert_not_called()
        self.assertEqual(_sha256(self.registry), registry_before)
        self.assertEqual(self.run_admin_calls, [])

        # 有 probe.run 与 config.write 的运维角色可检测、可出计划。
        with mock.patch.object(main, "_role_of", return_value="ops"), mock.patch.object(
            model_sync, "_gateway_call", return_value=(self.ok_body, None)
        ):
            allowed = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertTrue(allowed.json()["ok"])

        self.assertEqual(perm.READ_TOOL_ACTIONS["provider_model_diff"], "probe.run")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["model_sync"], "probe.run")
        self.assertEqual(perm.classify_route("POST", "/api/providers/deepseek/model-sync"), ("action", "probe.run"))
        self.assertEqual(perm.tool_action("propose_model_sync"), "probe.run")

    async def test_ac3_apply_permission_config_write_denied_without_change(self) -> None:
        diff = await self._detect()
        ops = self._selected_ops(diff, {"m-new"})
        self.assertEqual(perm.actions_for_ops(ops), ["config.write"], "endpoint.upsert 应用需要 config.write")
        plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "同步模型"})
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        registry_before = _sha256(self.registry)
        calls_before = len(self.run_admin_calls)
        for role in ("cost_admin", "internal_readonly"):
            with self.subTest(role=role), mock.patch.object(main, "_role_of", return_value=role):
                denied_plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "无权限"})
                self.assertEqual(denied_plan.status_code, 403, denied_plan.text)
                self.assertEqual(denied_plan.json()["action"], "config.write")
                denied_apply = await self.client.post("/api/change/apply", json={"change_token": token})
                self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
                self.assertEqual(denied_apply.json()["error"], "forbidden")
                self.assertEqual(denied_apply.json()["action"], "config.write")
        self.assertEqual(len(self.run_admin_calls), calls_before, "被拒的计划/应用不得调用网关二进制")
        self.assertEqual(_sha256(self.registry), registry_before)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertIn(token, main._plans, "被拒的应用不得消费计划")

    async def test_ac3_failure_codes_and_messages_clear_without_change(self) -> None:
        cases = (
            ("missing", "provider_not_found", 404, None, "没有这个接入方"),
            ("no-type", "models_url_missing", 422, None, "模型列表接口"),
            ("deepseek", "credential_unavailable", 409, ({"error": "credential_unavailable"}, 409), "凭证不可用"),
            (
                "deepseek",
                "models_http_error",
                502,
                ({"error": "models_http_error", "status": 401}, 502),
                "HTTP 401",
            ),
            ("deepseek", "models_unreachable", 502, ({"error": "models_unreachable"}, 502), "连不上"),
            ("deepseek", "models_invalid_json", 502, ({"error": "models_invalid_json"}, 502), "不是 JSON"),
            (
                "deepseek",
                "gateway_unreachable",
                502,
                ({"error": "gateway_unreachable", "detail": "ConnectError"}, 502),
                "网关不可达",
            ),
            ("deepseek", "gateway_invalid_json", 502, ({"error": "gateway_invalid_json"}, 502), "格式不对"),
            (
                "deepseek",
                "admin_token_not_configured",
                503,
                ({"error": "admin_token_not_configured"}, 503),
                "令牌",
            ),
        )
        for provider_id, code, status, gateway_value, expected_text in cases:
            with self.subTest(code=code):
                registry_before = _sha256(self.registry)
                admin_before = _sha256(self.admin_db)
                if gateway_value is None:
                    patcher = mock.patch.object(model_sync, "_gateway_call")
                else:
                    patcher = mock.patch.object(model_sync, "_gateway_call", return_value=gateway_value)
                with patcher as gateway:
                    response = await self.client.post(f"/api/providers/{provider_id}/model-sync")
                    tool = chat_tools.dispatch("provider_model_diff", {"provider_id": provider_id})
                self.assertEqual(response.status_code, status, response.text)
                body = response.json()
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"], code)
                self.assertNotIn("change_token", body, "失败不得生成变更计划")
                if code == "models_http_error":
                    self.assertEqual(body.get("status"), 401)
                self.assertFalse(tool["ok"])
                self.assertEqual(tool["code"], code)
                self.assertIn(expected_text, tool["error"])
                self.assertNotIn(tool["error"], (code, ""), "对话错误文案必须可理解：" + code)
                blocks, diagnostics = chat_a2ui.blocks_for_tool("provider_model_diff", tool, "p")
                self.assertEqual(diagnostics, [])
                self.assertEqual(blocks[0]["component"], "Text")
                self.assertEqual(blocks[0]["tone"], "warn")
                self.assertIn(tool["error"], blocks[0]["text"])
                if gateway_value is None:
                    gateway.assert_not_called()
                for payload in (response.text, str(tool)):
                    self.assertNotIn(CREDENTIAL_REF_SENTINEL, payload)
                    self.assertNotIn(ADMIN_TOKEN_SENTINEL, payload)
                self.assertEqual(_sha256(self.registry), registry_before, "失败不得修改登记库")
                self.assertEqual(_sha256(self.admin_db), admin_before, "失败不得写审计")
                self.assertEqual(self.run_admin_calls, [])
                self.assertEqual(main._plans, {})
                self.gateway_reload.assert_not_awaited()
                self.record_reload.assert_not_awaited()

        # 网关拒绝管理面令牌：两线都透传 503 gateway_auth_failed（设计 18 明确模型同步不接新文案映射），
        # 仍要求不泄露令牌、不生成变更。
        with mock.patch.object(model_sync, "_gateway_call", return_value=({"error": "gateway_auth_failed"}, 503)):
            response = await self.client.post("/api/providers/deepseek/model-sync")
            tool = chat_tools.dispatch("provider_model_diff", {"provider_id": "deepseek"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "gateway_auth_failed")
        self.assertFalse(tool["ok"])
        self.assertEqual(tool["code"], "gateway_auth_failed")
        self.assertTrue(tool["error"])
        self.assertNotIn(ADMIN_TOKEN_SENTINEL, response.text + str(tool))
        self.assertEqual(self.run_admin_calls, [])

    async def test_ac3_backend_and_page_error_code_mapping_parity(self) -> None:
        ts_source = (ADMIN_ROOT / "src" / "lib" / "providerModelSync.ts").read_text(encoding="utf-8")
        match = re.search(r"const SYNC_ERROR_TEXT[^{]*\{(.*?)\};", ts_source, re.S)
        self.assertIsNotNone(match, "前端缺少 SYNC_ERROR_TEXT 映射")
        ts_keys = set(re.findall(r"^\s*([a-z_]+):", match.group(1), re.M))
        self.assertEqual(ts_keys, set(model_sync.ERROR_TEXT), "页面与对话的稳定错误码映射必须一致")
        for code in model_sync.ERROR_TEXT:
            self.assertTrue(model_sync.ERROR_TEXT[code].strip(), "错误码缺少中文原因：" + code)
        self.assertIn("models_http_error", ts_source, "页面需单独处理上游 HTTP 状态码错误")
        self.assertIn("models_http_error", (ADMIN_ROOT / "server" / "chat" / "tools.py").read_text(encoding="utf-8"))

        # 对照：本地错误码与稳定码映射
        self.assertEqual(model_sync.ERROR_TEXT["models_url_missing"], "这个接入方的模板没有模型列表接口")
        self.assertEqual(model_sync.ERROR_TEXT["credential_unavailable"], "凭证不可用：确认密钥已入库，且网关总钥匙配置正确")


if __name__ == "__main__":
    unittest.main()
