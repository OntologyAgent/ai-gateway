"""议题 #70：接入点启停与模型组内排序（测试方案 docs/test/70-接入点启停与组内排序.md）。

覆盖管理面可自动化的部分：
- 页面线与 ChatUI 线共用 endpoint.upsert / endpoint.disable 与预览确认链路；确认后自动重载；
- 预览后取消零变化、不写审计、不触发重载；
- 等优先级上下移与「已登记的空思考档位」两个小缺口的 ChatUI 表单值传递；
- 只读角色无权预览/应用/校验/调用写表单，数据与路由零变化；非法优先级被拒。
"""

from __future__ import annotations

import copy
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.chat import routes as chat_routes
from server.chat import write as chat_write


def endpoint_upsert_op(
    *,
    endpoint_id: str,
    provider_id: str = "deepseek",
    model_name: str = "deepseek-v4",
    priority: object = 20,
    enabled: bool = True,
    effort_levels: object = ["low", "high"],
    effort_default: object = "high",
) -> dict:
    """页面 endpointOp 与 ChatUI endpoint_upsert 表单产出的同一份整行文档。"""
    op: dict = {
        "op": "endpoint.upsert",
        "id": endpoint_id,
        "provider_id": provider_id,
        "model_name": model_name,
        "native_format": "anthropic_messages",
        "upstream_model": "deepseek-v4",
        "base_url": "https://api.deepseek.com/anthropic",
        "model_kind": "chat",
        "priority": priority,
        "enabled": enabled,
        "model_version": "2026-01",
        "context_window": 64000,
        "max_output_tokens": 8192,
        "input_modalities": ["text", "image"],
    }
    if effort_levels is not None:
        op["effort_levels"] = effort_levels
    if effort_default is not None:
        op["effort_default"] = effort_default
    return op


class EndpointControlBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
                logo TEXT, logo_color TEXT, type TEXT, website TEXT, api_key_url TEXT,
                sort_order INTEGER, credential_hint TEXT, credential_fingerprint TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER,
                enabled INTEGER, model_version TEXT, context_window INTEGER,
                max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT, actor TEXT, source_ip TEXT, reason TEXT,
                result TEXT, ops_json TEXT, category TEXT, scope TEXT, detail TEXT, changes_json TEXT
            );
            INSERT INTO providers VALUES (
                'deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'logo.svg','#4d6bfe','deepseek',
                'https://www.deepseek.com','https://platform.deepseek.com/api_keys',5,'sk-…abcd','fp1'
            );
            INSERT INTO providers VALUES ('kimi','Kimi','KIMI_API_KEY',1,'','','kimi','','',NULL,'','');
            INSERT INTO endpoints VALUES (
                'e-on','deepseek','deepseek-v4','anthropic_messages','deepseek-v4','https://api.deepseek.com/anthropic',
                'chat',20,1,'2026-01',64000,8192,'["text","image"]','["low","high"]','high'
            );
            INSERT INTO endpoints VALUES (
                'e-empty','kimi','deepseek-v4','anthropic_messages','deepseek-v4','https://api.deepseek.com/anthropic',
                'chat',30,1,NULL,NULL,NULL,'["text"]','[]',NULL
            );
            INSERT INTO endpoints VALUES (
                'e-off','deepseek','deepseek-v4','anthropic_messages','deepseek-v4','https://api.deepseek.com/anthropic',
                'chat',10,0,NULL,NULL,NULL,NULL,NULL,NULL
            );
            INSERT INTO settings(key, value) VALUES ('usage.day_offset', '+08:00');
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT, cost_center TEXT, tenant_id TEXT);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT, expires_at TEXT, key_alias TEXT);
            INSERT INTO organizations VALUES ('org-off','internal',0,'停用组织','','t1');
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": "acc-70",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-70",
        }
        self.role = "platform_admin"
        self.admin_calls: list[dict] = []

        async def fake_run_admin(doc, plan_only):
            snapshot = copy.deepcopy(doc)
            self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
            changes = [
                {"op": op.get("op"), "id": op.get("id")}
                for op in (doc.get("ops") or [])
                if isinstance(op, dict)
            ]
            return 0, {"ok": True, "changes": changes, "reload_required": True}, None, None

        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
        self.record_reload = mock.AsyncMock()

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", new=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_estimate_impact", mock.Mock(return_value={"available": True, "reason": None, "model_groups": ["deepseek-flash"], "organizations": [], "keys": 0, "calls": 0, "window_days": 30})),
            mock.patch.object(main.catalog_governance_module, "validate_v12_ops", mock.Mock(return_value=None)),
            mock.patch.object(main.subscription_service, "plan_change", mock.Mock(return_value=(0, {"ok": True, "changes": []}, None))),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def registry_snapshot(self) -> dict:
        conn = sqlite3.connect(self.registry)
        try:
            out = {}
            for table in ("endpoints", "admin_changes"):
                out[table] = conn.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
            return out
        finally:
            conn.close()


class ChatEndpointFormEffortTests(EndpointControlBase):
    async def test_ac1_chat_endpoint_form_marks_registered_empty_effort_levels(self):
        before = self.registry_snapshot()
        empty = chat_write.propose("endpoint_upsert", {"id": "e-empty"})
        self.assertTrue(empty["ok"], empty)
        fields = {field["name"]: field for field in empty["form"]["fields"]}
        self.assertEqual(fields["effort_levels"]["value"], "", "空档位在输入框里仍显示空文本")
        self.assertEqual(
            empty["defaults"].get("effort_levels_empty"),
            "1",
            "已登记的空档位要作为隐藏默认值传给对话表单，避免提交时省略 effort_levels 被清成未登记",
        )

        unregistered = chat_write.propose("endpoint_upsert", {"id": "e-off"})
        self.assertTrue(unregistered["ok"], unregistered)
        self.assertNotEqual(
            unregistered["defaults"].get("effort_levels_empty"),
            "1",
            "没登记档位（NULL）不能标成已登记空数组",
        )

        with_levels = chat_write.propose("endpoint_upsert", {"id": "e-on"})
        self.assertTrue(with_levels["ok"], with_levels)
        fields = {field["name"]: field for field in with_levels["form"]["fields"]}
        self.assertEqual(fields["effort_levels"]["value"], "low, high")
        self.assertNotEqual(with_levels["defaults"].get("effort_levels_empty"), "1")

        disable = chat_write.propose("endpoint_disable", {"id": "e-on"})
        self.assertTrue(disable["ok"], disable)
        self.assertEqual(disable["form"]["action"], "plan_endpoint_disable")
        disable_fields = {field["name"]: field for field in disable["form"]["fields"]}
        self.assertEqual(disable_fields["enabled"]["type"], "checkbox")
        self.assertEqual(disable_fields["enabled"]["value"], "true")
        self.assertEqual(self.registry_snapshot(), before, "出表单不写库")


class EndpointControlFlowTests(EndpointControlBase):
    async def test_ac1_endpoint_disable_preview_cancel_zero_change_and_confirm_reloads(self):
        before = self.registry_snapshot()
        ops = [{"op": "endpoint.disable", "id": "e-on"}]
        plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "停用接入点 e-on"})
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["report"]["reload_required"], "停用启用中的接入点必须报告需要重载")
        self.assertEqual(self.admin_calls[-1]["plan_only"], True, "预览只 dry-run")
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"], ops)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self.registry_snapshot(), before, "预览后取消不写库、不写审计")

        # 未确认（取消）时不再调用 apply：数据、审计与重载都保持零变化。
        self.assertEqual(len(self.admin_calls), 1)
        self.assertEqual(self.registry_snapshot(), before)

        applied = await self.client.post("/api/change/apply", json={"change_token": body["change_token"]})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0, applied.text)
        last = self.admin_calls[-1]
        self.assertEqual(last["plan_only"], False)
        self.assertEqual(last["doc"]["ops"], ops)
        self.gateway_reload.assert_awaited_once()
        self.record_reload.assert_awaited_once()
        self.assertEqual(self.record_reload.await_args.args[2], last["doc"]["change_id"])

    async def test_ac2_priority_change_plan_apply_shared_and_invalid_priority_rejected(self):
        swap_ops = [
            endpoint_upsert_op(endpoint_id="e-on", provider_id="deepseek", priority=10),
            endpoint_upsert_op(
                endpoint_id="e-empty",
                provider_id="kimi",
                priority=20,
                effort_levels=[],
                effort_default=None,
            ),
        ]
        before = self.registry_snapshot()
        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": swap_ops, "reason": "同组上下移：交换 e-on 与 e-empty 优先级"},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["report"]["reload_required"])
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"], swap_ops)
        self.assertEqual(self.registry_snapshot(), before, "预览不写库")

        applied = await self.client.post("/api/change/apply", json={"change_token": body["change_token"]})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0, applied.text)
        self.assertEqual(self.admin_calls[-1]["plan_only"], False)
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"], swap_ops, "两条排序操作同一份计划落库")
        self.gateway_reload.assert_awaited_once()
        self.record_reload.assert_awaited_once()

        # 非法优先级在预览前被字段校验拒绝，不调用网关、不产生变更。
        calls_before = len(self.admin_calls)
        for bad in (10001, -1, "abc"):
            with self.subTest(priority=bad):
                response = await self.client.post(
                    "/api/change/plan",
                    json={
                        "ops": [endpoint_upsert_op(endpoint_id="e-on", priority=bad)],
                        "reason": "非法优先级",
                    },
                )
                self.assertEqual(response.status_code, 422, response.text)
                payload = response.json()
                self.assertEqual(payload.get("error"), "form_validation_failed", payload)
                self.assertIn("priority", {item.get("field") for item in payload.get("errors") or []})
        self.assertEqual(len(self.admin_calls), calls_before, "被拒绝的非法优先级不进入网关")
        self.assertEqual(self.registry_snapshot(), before, "非法优先级零变化")


class EndpointPermissionTests(EndpointControlBase):
    async def test_ac3_readonly_role_cannot_plan_apply_validate_or_propose_endpoint_writes(self):
        self.role = "platform_admin"
        ops = [{"op": "endpoint.disable", "id": "e-on"}]
        plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "管理员预览"})
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        calls_after_plan = len(self.admin_calls)
        before = self.registry_snapshot()
        self.gateway_reload.reset_mock()
        self.record_reload.reset_mock()

        self.role = "internal_readonly"
        self.assertFalse(perm.evaluate("internal_readonly", "config.write").allowed)
        self.assertTrue(perm.evaluate("internal_readonly", "config.read").allowed)

        # 只读账号仍能读接入点列表，但页面写入口（config.write）不渲染。
        listed = await self.client.get("/api/endpoints")
        self.assertEqual(listed.status_code, 200, listed.text)

        for denied_ops in (ops, [endpoint_upsert_op(endpoint_id="e-empty", priority=25, effort_levels=[], effort_default=None)]):
            with self.subTest(ops=denied_ops):
                response = await self.client.post(
                    "/api/change/plan", json={"ops": denied_ops, "reason": "只读尝试"}
                )
                self.assertEqual(response.status_code, 403, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "forbidden", body)
                self.assertEqual(body.get("action"), "config.write", body)

        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 403, applied.text)
        self.assertEqual(applied.json().get("action"), "config.write", applied.json())

        validated = await self.client.post(
            "/api/forms/validate", json={"kind": "endpoint_upsert", "values": {}}
        )
        self.assertEqual(validated.status_code, 403, validated.text)
        self.assertEqual(validated.json().get("action"), "config.write", validated.json())
        spec = await self.client.get("/api/forms/endpoint_upsert")
        self.assertEqual(spec.status_code, 403, spec.text)

        tool_names = [item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")]
        self.assertNotIn("propose_endpoint_upsert", tool_names)
        self.assertNotIn("propose_endpoint_disable", tool_names)
        self.assertFalse(
            chat_routes._tool_allowed("internal_readonly", "propose_endpoint_upsert", {}),
            "只读角色不能调用对话端点写表单",
        )
        self.assertTrue(
            chat_routes._tool_allowed("internal_readonly", "list_endpoints", {}),
            "只读角色仍可查询接入点",
        )

        self.assertEqual(len(self.admin_calls), calls_after_plan, "无权限请求不得进入网关")
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self.registry_snapshot(), before, "无权限尝试零变化")


if __name__ == "__main__":
    unittest.main()
