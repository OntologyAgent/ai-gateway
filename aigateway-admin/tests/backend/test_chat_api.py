"""对话通道接口与工具单测：DSML 守门、对话路由、只读工具分发。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import dsml
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from tests.backend.portal_fixture import expected_chat_tool_count

def _today() -> str:
    """按调用时刻取当前 UTC 日期，避免模块加载时固化日期随跨日漂移。"""
    return datetime.now(timezone.utc).date().isoformat()


class DsmlTests(unittest.TestCase):
    def test_looks_like_and_parse(self):
        self.assertFalse(dsml.looks_like_dsml("普通文本"))
        self.assertTrue(dsml.looks_like_dsml(dsml.SAMPLE))
        calls = dsml.parse_dsml_calls(dsml.SAMPLE)
        self.assertIsNotNone(calls)
        self.assertEqual(calls[0]["name"], "probe_endpoint")
        self.assertEqual(json.loads(calls[0]["arguments"]), {"endpoint_id": "deepseek-flash"})
        self.assertEqual(calls[1]["name"], "list_keys")
        self.assertEqual(json.loads(calls[1]["arguments"]), {})
        simple = '<｜DSML｜invoke name="x"><｜DSML｜parameter name="a">{"k": 1}</｜DSML｜parameter></｜DSML｜invoke>'
        parsed = dsml.parse_dsml_calls(simple)
        self.assertEqual(json.loads(parsed[0]["arguments"]), {"a": {"k": 1}})
        plain_string = '<｜｜DSML｜｜invoke name="x"><｜｜DSML｜｜parameter name="arguments" string="true">not json</｜｜DSML｜｜parameter></｜｜DSML｜｜invoke>'
        wrapped = dsml.parse_dsml_calls(plain_string)
        self.assertEqual(wrapped[0]["arguments"], "not json")
        self.assertIsNone(dsml.parse_dsml_calls("只有正文"))

    def test_text_gate_holds_prefix_and_shuts(self):
        gate = dsml.TextGate()
        out = gate.feed("你好")
        self.assertEqual(out, "")
        out = gate.feed("，世界" + "<｜｜DSML｜｜ calls>")
        self.assertEqual(out, "你好，世界")
        self.assertTrue(gate.shut)
        self.assertIn("DSML", gate.leaked)
        self.assertEqual(gate.feed("后续"), "")
        self.assertIn("后续", gate.leaked)
        self.assertEqual(gate.close(), "")

        gate2 = dsml.TextGate()
        self.assertEqual(gate2.feed("abc"), "")
        self.assertEqual(gate2.close(), "abc")

    def test_selftest_passes(self):
        self.assertEqual(dsml._selftest(), 0)


class ChatApiTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT, actor TEXT, source_ip TEXT, reason TEXT, result TEXT, ops_json TEXT, category TEXT, scope TEXT, detail TEXT, changes_json TEXT);"
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
            "INSERT INTO admin_changes VALUES ('c-1','2026-12-18T00:00:00Z','root','127.0.0.1','初始化','applied','[{\"op\":\"provider.upsert\"}]','config',NULL,'说明','[]');"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER, PRIMARY KEY (user_id, organization_id));"
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER, PRIMARY KEY (team_id, user_id));"
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER, kill_switch INTEGER DEFAULT 0);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER DEFAULT 0, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT);"
            "INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');"
            "INSERT INTO users VALUES ('sub-1','t1','internal','alice','alice','alice',1,'active');"
            "INSERT INTO organization_memberships VALUES ('sub-1','org-a','org_member',1);"
            "INSERT INTO dictionary_entries VALUES ('application','app1','t1','应用一',1);"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('k1','t1','h1',1,'sub-1','org-a',0);"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT, PRIMARY KEY(day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code));"
            "CREATE TABLE usage_events (request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT, subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT, tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
        )
        today = _today()
        conn.execute("INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (today, "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "e1", 200, 1, 0, 0, 10, 5, 0, 0, f"{today}T00:00:00Z"))
        conn.commit(); conn.close()
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root", "kind": "internal", "session_id": "s1"}
        self.role = "platform_admin"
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
        ]
        for p in self.patches:
            p.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        self.tmp.cleanup()

    async def test_chat_routes_info_logs_and_validation(self):
        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.status_code, 200, info.text)
        body = info.json()
        self.assertFalse(body["configured"])
        self.assertEqual(len(body["tools"]), expected_chat_tool_count("platform_admin"))
        self.assertEqual(len(body["tools"]), len(chat_tools.DECLARATIONS) + len(chat_write.WRITE_KINDS) + 1)
        expected_tools = [item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")]
        self.assertEqual(body["tools"], expected_tools, "/api/chat/info 工具清单应与当前角色裁剪结果一致")
        self.assertEqual(len(body["tools"]), len(set(body["tools"])), "工具清单不得重复")
        for name in (
            "list_organizations",
            "list_provider_balances",
            "list_provider_balance_history",
            "list_tracking_sources",
            "list_tracking_runs",
            "list_alerts",
            "list_quotas",
            "list_model_groups",
            "propose_tracking_run",
            "propose_key_set_expiry",
            "propose_alert_channel_upsert",
            "propose_alert_rule_upsert",
            "propose_alert_silence_add",
            "propose_alert_silence_end",
            "propose_alert_event_ack",
            "propose_alert_evaluate",
            "propose_subscription_lifecycle_run",
            "propose_cost_allocation_run",
            "propose_model_sync",
            "propose_usage_rebuild",
            "propose_change",
        ):
            self.assertIn(name, body["tools"])

        unknown = await self.client.get("/api/chat/conversation/missing")
        self.assertEqual(unknown.status_code, 404)
        chat_logs.record_turn(
            str(self.admin), conversation_id="conv-1", account_id="acc-1", role="platform_admin",
            user_message="你好", answer="你好，有什么可以帮你", tool_calls=[], diagnostics=[],
            model="deepseek-flash", status="ok",
        )
        conv = await self.client.get("/api/chat/conversation/conv-1")
        self.assertEqual(conv.status_code, 200, conv.text)
        self.assertTrue(conv.json()["from_log"])
        self.assertTrue(conv.json()["messages"])
        logs = await self.client.get("/api/chat/logs?conversation_id=conv-1")
        self.assertEqual(logs.status_code, 200, logs.text)
        self.assertEqual(len(logs.json()["turns"]), 1)
        self.assertTrue(logs.json()["redacted"])

        bad_json = await self.client.post("/api/chat", content="not json")
        self.assertEqual(bad_json.status_code, 422)
        empty = await self.client.post("/api/chat", json={"message": "   "})
        self.assertEqual(empty.status_code, 422)
        too_long = await self.client.post("/api/chat", json={"message": "x" * 4001})
        self.assertEqual(too_long.status_code, 422)

        self.role = "internal_readonly"
        readonly_info = await self.client.get("/api/chat/info")
        self.assertEqual(readonly_info.status_code, 200, readonly_info.text)
        readonly_tools = readonly_info.json()["tools"]
        self.assertEqual(len(readonly_tools), expected_chat_tool_count("internal_readonly"))
        expected_readonly = [
            item["function"]["name"]
            for item in chat_tools.tool_schemas()
            if perm.evaluate("internal_readonly", perm.READ_TOOL_ACTIONS.get(item["function"]["name"], "")).allowed
            and (item["function"]["name"] != "list_auth_events" or perm.audit_filter_for("internal_readonly") is None)
        ]
        self.assertEqual(len(readonly_tools), len(expected_readonly))
        self.assertEqual(
            readonly_tools,
            [item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")],
            "内部只读工具清单应与角色裁剪结果一致",
        )
        self.assertEqual(len(readonly_tools), len(set(readonly_tools)))
        self.assertFalse(any(name.startswith("propose_") for name in readonly_tools))
        for name in (
            "list_alerts", "list_quotas", "list_provider_balances",
            "list_provider_balance_history", "list_tracking_sources", "list_tracking_runs",
        ):
            self.assertIn(name, readonly_tools)
        forbidden_log = await self.client.get("/api/chat/logs?account_id=someone-else")
        self.assertEqual(forbidden_log.status_code, 403)
        self.role = "machine"
        forbidden_info = await self.client.get("/api/chat/info")
        self.assertEqual(forbidden_info.status_code, 403)

    async def test_chat_selftests_pass(self):
        self.assertEqual(chat_routes._selftest(), 0)
        self.assertEqual(chat_write._selftest(), 0)

    async def test_tool_usage_events_filters_status_code_and_keeps_not_captured(self):
        conn = sqlite3.connect(self.usage)
        try:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "INSERT INTO usage_events (request_id, ts, org_id, virtual_key_id, model, status_code, tokens_in, tokens_out, usage_state, latency_ms, endpoint_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("req-200", now, "org-a", "k1", "m-alpha", 200, 10, 5, "captured", 12, "e1"),
            )
            conn.execute(
                "INSERT INTO usage_events (request_id, ts, org_id, virtual_key_id, model, status_code, tokens_in, tokens_out, usage_state, latency_ms, endpoint_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("req-500", now, "org-a", "k1", "m-alpha", 500, None, None, "not_captured", 20, "e1"),
            )
            conn.commit()
        finally:
            conn.close()
        filtered = chat_tools.tool_usage_events({"window_hours": 24, "status": "500"})
        self.assertEqual(filtered.get("ok"), True, filtered)
        self.assertEqual([row["request_id"] for row in filtered["events"]], ["req-500"])
        self.assertEqual(filtered["events"][0]["status_code"], 500)
        self.assertEqual(filtered["events"][0]["usage_state"], "not_captured")
        self.assertIsNone(filtered["events"][0]["tokens_in"])
        self.assertIsNone(filtered["events"][0]["tokens_out"])
        all_rows = chat_tools.tool_usage_events({"window_hours": 24, "limit": 10})
        self.assertEqual(all_rows.get("ok"), True, all_rows)
        self.assertEqual({row["request_id"] for row in all_rows["events"]}, {"req-200", "req-500"})
        self.assertEqual({row["status_code"] for row in all_rows["events"]}, {200, 500})
        self.assertIn("usage_state", all_rows["events"][0])

    async def test_tool_dispatch_read_tools(self):
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root", "kind": "internal", "session_id": "s1"}
        cases = [
            ("list_organizations", {}), ("list_dictionary", {}),
            ("list_users", {}), ("list_teams", {}), ("list_projects", {}), ("list_agents", {}),
            ("list_providers", {}), ("list_keys", {}),
            ("list_prices", {}), ("list_price_rules", {}), ("list_changes", {}),
            ("list_model_aliases", {}), ("list_endpoint_price_bindings", {}),
            ("list_provider_fees", {}), ("list_credit_packs", {}), ("list_billing_plans", {}),
            ("list_subscription_templates", {}), ("list_subscriptions", {}),
            ("list_change_proposals", {}), ("tracking_status", {}),
            ("list_tracking_sources", {}), ("list_tracking_runs", {}), ("list_provider_balances", {}),
            ("list_provider_balance_history", {"provider_id": "deepseek"}),
            ("list_accounts", {}), ("list_permission_matrix", {}), ("list_auth_events", {}),
            ("list_alerts", {}), ("list_quotas", {}), ("list_model_groups", {}),
            ("list_backups", {}),
            ("usage_summary", {"window_days": 1}), ("usage_events", {"limit": 5}),
            ("usage_unpriced", {}), ("usage_timezone_status", {}), ("usage_health", {}),
        ]
        for name, args in cases:
            # list_keys、list_teams 与 list_organizations 要求显式会话上下文（失败关闭，缺上下文零数据）。
            context = self.ctx if name in ("list_keys", "list_teams", "list_organizations") else None
            result = chat_tools.dispatch(name, args, role="platform_admin", ctx=context)
            self.assertTrue(result.get("ok"), (name, result))
        # 声明表里的每个只读工具都能被分发器找到（缺 handler 会返回“没有这个工具”）
        self.assertEqual({item["name"] for item in chat_tools.DECLARATIONS}, set(perm.READ_TOOL_ACTIONS))
        declared_names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertEqual(len(chat_tools.DECLARATIONS), len(chat_tools.READ_TOOLS))
        self.assertEqual(len(chat_tools.DECLARATIONS), len(chat_tools.handlers()))
        self.assertEqual(set(declared_names), {item["name"] for item in chat_tools.READ_TOOLS})
        self.assertEqual(len(declared_names), len(set(declared_names)), "读工具名不得重复")
        for item in chat_tools.DECLARATIONS:
            result = chat_tools.dispatch(item["name"], {}, role="platform_admin")
            self.assertIsInstance(result, dict, item["name"])
            self.assertNotIn("没有这个工具", str(result.get("error") or ""), item["name"])
        users = chat_tools.dispatch("list_users", {})
        self.assertEqual(users["users"][0]["id"], "sub-1")
        alerts = chat_tools.dispatch("list_alerts", {})
        self.assertIn("rules", alerts)
        self.assertIn("events", alerts)
        self.assertIn("channels", alerts)
        self.assertIn("silences", alerts)
        orgs = chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)
        self.assertEqual(orgs["ok"], True)
        self.assertTrue(orgs.get("organizations"))
        changes = chat_tools.dispatch("list_changes", {"limit": 5})
        self.assertEqual(changes["ok"], True)
        self.assertEqual(changes["changes"][0]["change_id"], "c-1")
        self.assertEqual(changes["changes"][0]["ops"], ["provider.upsert"])
        bad_changes = chat_tools.dispatch("list_changes", {"category": "bogus"})
        self.assertFalse(bad_changes["ok"])

    def test_gateway_tools_with_fake_gateway(self):
        responses = {
            "/admin/version": {"version": "1.2.1", "build_commit": "abc", "started_at": "2026-12-19T00:00:00Z", "uptime_seconds": 12},
            "/admin/snapshot": {"in_sync": False, "endpoint_count": 2, "content_hash": "h1", "loaded_at": "2026-12-19T00:00:00Z"},
            "/admin/config": {"items": [
                {"name": "A", "configured": True, "required": True, "secret": False},
                {"name": "B", "configured": False, "required": True, "secret": True},
            ]},
            "/admin/schema": {"registry": {"compatible": True, "missing": [], "last_migration_at": "2026-12-01T00:00:00Z"}},
            "/admin/routes": {"loaded_at": "2026-12-19T00:00:00Z", "content_hash": "h1", "groups": [
                {"model": "m", "endpoints": [{"id": "e1", "provider_id": "deepseek", "upstream_model": "m", "priority": 1, "native_format": "openai_chat"}]},
            ]},
            "/admin/circuits": {"circuits": [{"endpoint_id": "e1", "state": "closed"}]},
            "/admin/backups": {"bundles": [{"bundle": "b1"}]},
            "/admin/usage-health": {
                "sink": "sqlite",
                "queue": {
                    "capacity": 1024,
                    "queued": 2,
                    "dropped": 3,
                    "dropped_closed": 0,
                    "missing_model": 1,
                    "attribution_discards": 4,
                },
                "write": {"count": 9, "failed": 1, "last_ms": 2, "max_ms": 7},
            },
        }
        def fake_gateway(method, path):
            if path.startswith("/admin/routes?model="):
                return responses["/admin/routes"], None
            return responses.get(path), None
        with mock.patch.object(chat_tools, "_gateway_json", side_effect=fake_gateway):
            status = chat_tools.tool_gateway_status({})
            self.assertTrue(status["ok"])
            self.assertFalse(status["snapshot"]["in_sync"])
            runtime = chat_tools.tool_runtime_config({})
            self.assertEqual(runtime["missing_required"], ["B"])
            schema = chat_tools.tool_schema_status({})
            self.assertEqual(schema["stores"][0]["store"], "登记库")
            routes = chat_tools.tool_routes_for_model({"model": "m"})
            self.assertTrue(routes["ok"])
            circuits = chat_tools.tool_list_circuits({})
            self.assertTrue(circuits["ok"])
            backups = chat_tools.tool_list_backups({})
            self.assertTrue(backups["ok"])
            health = chat_tools.tool_usage_health({})
            self.assertTrue(health["ok"])
            self.assertTrue(health["gateway"]["ok"])
            self.assertEqual(health["gateway"]["queue"]["capacity"], 1024)
            self.assertEqual(health["gateway"]["queue"]["dropped"], 3)
            self.assertEqual(health["gateway"]["write"]["count"], 9)
            self.assertEqual(health["gateway"]["write"]["max_ms"], 7)
            self.assertNotIn("数据库", str(health.get("usage_db", {})))
        with mock.patch.object(chat_tools, "_gateway_json", return_value=(None, "网关不可达")):
            failed = chat_tools.tool_gateway_status({})
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["error"], "网关不可达")
