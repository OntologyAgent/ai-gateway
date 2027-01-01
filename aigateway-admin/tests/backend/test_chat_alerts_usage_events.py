"""议题 #242 用对话查告警规则与用量事件：共享投影、筛选分页、权限与既有工具回归。"""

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
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.core.v12_schema import V12_SCHEMA_SQL
from server.system import alerts as system_alerts

QUOTA_RULE = "quota-default"
UPSTREAM_RULE = "upstream-default"
WEBHOOK_SENTINEL = "SENTINEL-HEADER-242-b7e1"
W_FROM = "2026-12-20T00:00:00Z"
W_TO = "2026-12-22T00:00:00Z"

USAGE_EVENT_ROWS = [
    # request_id, ts, org_id, org_kind, subject_kind, subject_id, virtual_key_id, project_id,
    # application_id, tool_id, model, endpoint_id, status_code, tokens_in, tokens_out,
    # cached_tokens, usage_state, latency_ms, ttft_ms,
    # project_source, application_source, tool_source
    ("req-a", "2026-12-20T01:00:00Z", "org-a", "internal", "user", "sub-1", "k1", "p1",
     "app1", "tool1", "m-alpha", "e1", 200, 10, 5, 0, "captured", 12, 3, "key", "request", None),
    ("req-b", "2026-12-20T02:00:00Z", "org-b", "external", "", "", "k2", "",
     "", "", "m-beta", "e2", 401, None, None, 0, "not_captured", 8, None, None, None, None),
    ("req-c", "2026-12-20T03:00:00Z", "org-a", "internal", "user", "sub-1", "k1", "p1",
     "app1", "tool1", "m-alpha", "e1", 500, 0, 0, 0, "captured", 20, 5, "request", "key", "key"),
    ("req-d", "2026-12-21T00:00:00Z", "org-a", "internal", "user", "sub-1", "k1", "p1",
     "app1", "tool1", "m-alpha", "e1", 502, 1, 2, 0, "captured", 30, 7, "key", "key", "key"),
    ("req-aa", "2026-12-21T00:00:00Z", "org-a", "internal", "user", "sub-1", "k1", "p1",
     "app1", "tool1", "m-alpha", "e1", 200, 2, 3, 0, "captured", 11, 4, None, None, None),
]


class ChatAlertsUsageEventsBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.admin)
        conn.executescript(V12_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
            "VALUES ('ops-hook','webhook','运维群',?,1,'root','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')",
            (json.dumps({"url_ref": "AGW_NOTIFY_WEBHOOK_URL", "headers": {"X-Trace": WEBHOOK_SENTINEL}}),),
        )
        conn.execute(
            "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
            "VALUES ('mail-ops','email','值守邮件',?,1,'root','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')",
            (
                json.dumps(
                    {
                        "host": "smtp.example.com",
                        "port": 465,
                        "password_ref": "AGW_SMTP_PASS",
                        "from": "ops@example.com",
                        "to": ["oncall@example.com"],
                        "tls": "ssl",
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, recipients_json, subscriber_roles_json, updated_by, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                QUOTA_RULE, "quota_threshold", "配额阈值告警", 1,
                json.dumps({"thresholds": [50, 80, 100]}), '["ops-hook"]',
                '["ops@example.com"]', '["ops","internal_readonly"]', "root", "2026-12-01T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, recipients_json, subscriber_roles_json, updated_by, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                UPSTREAM_RULE, "upstream_failure", "上游故障告警", 1,
                json.dumps({"circuit_open": True, "consecutive_5xx": 5, "ttft_degradation_percent": 100}),
                '["ops-hook","mail-ops"]', '["ops@example.com"]', '["ops"]', "root", "2026-12-01T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO alert_events (ts, rule_id, kind, severity, title, detail_json, status) VALUES (?,?,?,?,?,?,?)",
            (
                "2026-12-02T01:00:00Z", QUOTA_RULE, "quota_threshold", "warning", "配额 80%",
                json.dumps({"metric": "quota_threshold", "percent": 80, "scope_id": "org-a"}, ensure_ascii=False),
                "open",
            ),
        )
        conn.execute(
            "INSERT INTO alert_events (ts, rule_id, kind, severity, title, detail_json, status, acknowledged_by, acknowledged_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "2026-12-02T02:00:00Z", UPSTREAM_RULE, "upstream_failure", "critical", "上游连续失败",
                json.dumps(
                    {
                        "metric": "consecutive_failures", "provider_id": "deepseek", "source_id": "pricing",
                        "consecutive_failures": 5, "threshold": 5, "error": "token=[已脱敏]",
                    },
                    ensure_ascii=False,
                ),
                "acknowledged", "root", "2026-12-02T03:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO alert_events (ts, rule_id, kind, severity, title, detail_json, status) VALUES (?,?,?,?,?,?,?)",
            (
                "2026-12-02T03:00:00Z", QUOTA_RULE, "quota_threshold", "warning", "配额 100%",
                json.dumps({"metric": "quota_threshold", "percent": 100, "scope_id": "org-a"}, ensure_ascii=False),
                "open",
            ),
        )
        conn.commit()
        conn.close()

        # 登记库/身份库只建最小结构，测试只走告警与用量事件路径。
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT, actor TEXT, source_ip TEXT, reason TEXT, result TEXT, ops_json TEXT, category TEXT, scope TEXT, detail TEXT, changes_json TEXT);"
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT, login_name TEXT, display_name TEXT, enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT, PRIMARY KEY(day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code));"
            "CREATE TABLE usage_events (request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT, subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT, tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER, project_source TEXT, application_source TEXT, tool_source TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
        )
        conn.executemany(
            "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            USAGE_EVENT_ROWS,
        )
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("req-now", now, "org-a", "internal", "user", "sub-1", "k1", "p1", "app1", "tool1",
             "m-alpha", "e1", 500, 4, 6, 0, "captured", 15, 2, "key", None, "request"),
        )
        conn.commit()
        conn.close()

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
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _alert_rows(self) -> dict:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            return {
                table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()]
                for table in ("alert_rules", "alert_events", "notification_channels")
            }
        finally:
            conn.close()

    def _insert_events(self, rule_id: str, kind: str, count: int) -> list[int]:
        conn = sqlite3.connect(self.admin)
        try:
            ids = []
            for index in range(count):
                cur = conn.execute(
                    "INSERT INTO alert_events (ts, rule_id, kind, severity, title, detail_json, status) VALUES (?,?,?,?,?,?,?)",
                    (
                        f"2026-12-03T00:{index // 60:02d}:{index % 60:02d}Z", rule_id, kind,
                        "warning", f"批量事件 {index}", "{}", "open",
                    ),
                )
                ids.append(int(cur.lastrowid))
            conn.commit()
            return ids
        finally:
            conn.close()

    def _logged_tool_calls(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        try:
            row = conn.execute("SELECT tool_calls_json FROM chat_turn_logs ORDER BY id DESC LIMIT 1").fetchone()
            return json.loads(row[0]) if row and row[0] else []
        finally:
            conn.close()

    async def test_alert_tool_and_api_return_rule_config_recipients_and_event_detail(self) -> None:
        self.assertTrue(
            callable(getattr(system_alerts, "rule_config_summary", None)),
            "server.system.alerts 需要导出 rule_config_summary(kind, config)",
        )
        self.assertTrue(
            callable(getattr(system_alerts, "event_detail_summary", None)),
            "server.system.alerts 需要导出 event_detail_summary(detail)",
        )
        api = await self.client.get("/api/alerts?limit=50")
        self.assertEqual(api.status_code, 200, api.text)
        api_body = api.json()
        api_rules = {item["id"]: item for item in api_body["rules"]}
        api_events = {item["id"]: item for item in api_body["events"]}
        api_channels = {item["id"]: item for item in api_body["channels"]}

        before = self._alert_rows()
        tool_result = chat_tools.dispatch("list_alerts", {"limit": 50}, role="platform_admin")
        after = self._alert_rows()
        self.assertTrue(tool_result.get("ok"), tool_result)
        self.assertEqual(before, after, "list_alerts 工具只读，不改告警规则、事件与渠道")

        tool_rules = {item["id"]: item for item in tool_result.get("rules", [])}
        for rid in (QUOTA_RULE, UPSTREAM_RULE):
            self.assertIn(rid, tool_rules, f"list_alerts 缺少规则 {rid}")
            self.assertIn(rid, api_rules)
            rule = tool_rules[rid]
            for key in (
                "id", "kind", "name", "enabled", "config", "config_summary", "channel_ids",
                "recipients", "subscriber_roles", "updated_by", "updated_at",
            ):
                self.assertIn(key, rule, f"list_alerts 规则缺少字段 {key}")
                self.assertEqual(rule[key], api_rules[rid].get(key), (rid, key))
            self.assertIsInstance(rule["config_summary"], str, rid)
            self.assertTrue(rule["config_summary"].strip(), f"{rid} 的 config_summary 不能为空")

        quota_summary = system_alerts.rule_config_summary("quota_threshold", tool_rules[QUOTA_RULE]["config"])
        self.assertEqual(tool_rules[QUOTA_RULE]["config_summary"], quota_summary)
        for token in ("50", "80", "100"):
            self.assertIn(token, quota_summary, f"配额阈值摘要应包含 {token}")
        upstream_summary = system_alerts.rule_config_summary(
            "upstream_failure", tool_rules[UPSTREAM_RULE]["config"]
        )
        self.assertEqual(tool_rules[UPSTREAM_RULE]["config_summary"], upstream_summary)
        self.assertIn("5", upstream_summary)
        self.assertIn("100", upstream_summary)

        tool_events = {item["id"]: item for item in tool_result.get("events", [])}
        self.assertTrue(tool_events, "list_alerts 应返回最近告警事件")
        for eid, event in tool_events.items():
            if eid not in api_events:
                continue
            for key in (
                "id", "ts", "rule_id", "kind", "severity", "title", "detail", "detail_summary",
                "status", "acknowledged_by", "acknowledged_at",
            ):
                self.assertIn(key, event, f"list_alerts 事件缺少字段 {key}")
                self.assertEqual(event[key], api_events[eid].get(key), (eid, key))
            self.assertEqual(
                event["detail_summary"],
                system_alerts.event_detail_summary(event["detail"]),
                eid,
            )
            self.assertIsInstance(event["detail_summary"], str, eid)
            self.assertTrue(event["detail_summary"].strip(), f"事件 {eid} 的 detail_summary 不能为空")

        upstream_events = [item for item in tool_events.values() if item.get("rule_id") == UPSTREAM_RULE]
        self.assertTrue(upstream_events)
        detail_summary = upstream_events[0]["detail_summary"]
        self.assertRegex(detail_summary, r"[\u4e00-\u9fff]", "事件详情摘要应为中文可读文本")
        self.assertIn("5", detail_summary)

        for label, payload in (("告警接口", api_body), ("对话工具", tool_result)):
            blob = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(WEBHOOK_SENTINEL, blob, f"{label}不得返回渠道头值")
        hook_config = {item["id"]: item for item in tool_result.get("channels", [])}["ops-hook"]["config"]
        self.assertEqual(hook_config, api_channels["ops-hook"]["config"])
        self.assertIn("AGW_NOTIFY_WEBHOOK_URL", json.dumps(hook_config))
        self.assertIn("X-Trace", json.dumps(hook_config), "渠道头只保留名称，不含值")
        self.assertEqual(api_channels["mail-ops"]["config"].get("host"), "smtp.example.com")

        blocks, diag = chat_a2ui.blocks_for_tool("list_alerts", tool_result, "p")
        self.assertEqual(diag, [])
        self.assertEqual([item.get("title") for item in blocks[:2]], ["告警规则", "最近告警事件"])
        rule_headers = blocks[0]["columns"]
        self.assertTrue(any("阈值" in header or "条件" in header for header in rule_headers), rule_headers)
        self.assertTrue(any("收件人" in header for header in rule_headers), rule_headers)
        self.assertTrue(any("订阅角色" in header for header in rule_headers), rule_headers)
        self.assertTrue(any("详情" in header for header in blocks[1]["columns"]), blocks[1]["columns"])
        rule_cells = [str(cell) for row in blocks[0]["rows"] for cell in row]
        self.assertTrue(any(quota_summary in cell for cell in rule_cells), "规则表应展示配置摘要")
        self.assertTrue(any("ops@example.com" in cell for cell in rule_cells), "规则表应展示收件人")
        self.assertTrue(any("internal_readonly" in cell for cell in rule_cells), "规则表应展示订阅角色")
        event_cells = [str(cell) for row in blocks[1]["rows"] for cell in row]
        self.assertTrue(any(detail_summary in cell for cell in event_cells), "事件表应展示详情摘要")

    def test_list_alerts_filters_events_by_rule_id_and_kind(self) -> None:
        bulk_ids = self._insert_events(QUOTA_RULE, "quota_threshold", 55)
        by_rule = chat_tools.dispatch(
            "list_alerts", {"rule_id": UPSTREAM_RULE, "limit": 10}, role="platform_admin"
        )
        self.assertTrue(by_rule.get("ok"), by_rule)
        self.assertTrue(by_rule["events"], "按规则过滤应返回该规则的事件")
        self.assertIn("rule_id", by_rule["events"][0], "告警事件需要返回 rule_id")
        self.assertEqual({item["rule_id"] for item in by_rule["events"]}, {UPSTREAM_RULE})
        self.assertEqual(len(by_rule["events"]), 1)

        by_kind = chat_tools.dispatch(
            "list_alerts", {"kind": "quota_threshold", "limit": 500}, role="platform_admin"
        )
        self.assertTrue(by_kind.get("ok"), by_kind)
        self.assertEqual(len(by_kind["events"]), 50, "事件条数上限为 50")
        self.assertEqual({item["kind"] for item in by_kind["events"]}, {"quota_threshold"})
        ids = [item["id"] for item in by_kind["events"]]
        self.assertEqual(ids, sorted(ids, reverse=True), "事件按新到旧")
        self.assertEqual(ids[0], max(bulk_ids), "最新事件应排第一")

        defaulted = chat_tools.dispatch("list_alerts", {"kind": "quota_threshold"}, role="platform_admin")
        self.assertTrue(defaulted.get("ok"), defaulted)
        self.assertEqual(len(defaulted["events"]), 20, "事件默认返回 20 条")

        both = chat_tools.dispatch(
            "list_alerts", {"rule_id": UPSTREAM_RULE, "kind": "quota_threshold"}, role="platform_admin"
        )
        self.assertTrue(both.get("ok"), both)
        self.assertEqual(both["events"], [])
        self.assertIn(UPSTREAM_RULE, {item["id"] for item in both["rules"]})

    async def test_api_usage_events_filters_by_request_id_and_validates_request_id(self) -> None:
        response = await self.client.get(
            "/api/usage/events",
            params={"request_id": "req-b", "from": W_FROM, "to": W_TO},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        for key in ("total", "failed", "rejected", "tokens_in", "tokens_out", "limit", "offset", "rows", "sampled_at"):
            self.assertIn(key, body)
        self.assertEqual(body["total"], 1)
        self.assertEqual([row["request_id"] for row in body["rows"]], ["req-b"])
        self.assertEqual(body["rejected"], 1)
        self.assertEqual(body["failed"], 0)
        self.assertEqual(body["rows"][0]["status_code"], 401)

        mismatch = await self.client.get(
            "/api/usage/events",
            params={"request_id": "req-b", "status": "5xx", "from": W_FROM, "to": W_TO},
        )
        self.assertEqual(mismatch.status_code, 200, mismatch.text)
        self.assertEqual(mismatch.json()["total"], 0)
        self.assertEqual(mismatch.json()["rows"], [])

        missing = await self.client.get(
            "/api/usage/events",
            params={"request_id": "req-missing", "from": W_FROM, "to": W_TO},
        )
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertEqual(missing.json()["total"], 0)

        bad = await self.client.get("/api/usage/events", params={"request_id": "req!bad"})
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(bad.json().get("error"), "invalid_request_id")
        self.assertRegex(str(bad.json().get("detail") or ""), r"[\u4e00-\u9fff]")

        too_long = await self.client.get("/api/usage/events", params={"request_id": "x" * 129})
        self.assertEqual(too_long.status_code, 422, too_long.text)
        self.assertEqual(too_long.json().get("error"), "invalid_request_id")

    async def test_tool_usage_events_supports_request_id_dates_status_class_and_pagination(self) -> None:
        result = chat_tools.dispatch(
            "usage_events", {"from": W_FROM, "to": W_TO, "limit": 50}, role="platform_admin"
        )
        self.assertTrue(result.get("ok"), result)
        for key in ("events", "total", "failed", "rejected", "tokens_in", "tokens_out", "limit", "offset", "returned"):
            self.assertIn(key, result, f"usage_events 返回缺少 {key}")
        expected_order = ["req-aa", "req-d", "req-c", "req-b", "req-a"]
        self.assertEqual([row["request_id"] for row in result["events"]], expected_order)
        self.assertEqual(result["total"], 5)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(result["tokens_in"], 13)
        self.assertEqual(result["tokens_out"], 10)
        self.assertEqual(result["limit"], 50)
        self.assertEqual(result["offset"], 0)
        self.assertEqual(result["returned"], 5)
        expected_columns = set(main.EVENT_COLUMNS)
        for row in result["events"]:
            self.assertEqual(set(row.keys()), expected_columns, "事件行字段应与页面 EVENT_COLUMNS 完全一致")
            self.assertEqual(row["request_id"], row["request_id"])
        req_b = {row["request_id"]: row for row in result["events"]}["req-b"]
        self.assertEqual(req_b["status_code"], 401)
        self.assertEqual(req_b["usage_state"], "not_captured")
        self.assertIsNone(req_b["tokens_in"])
        self.assertEqual(req_b["latency_ms"], 8)
        events_by_id = {row["request_id"]: row for row in result["events"]}
        self.assertEqual(events_by_id["req-a"]["project_source"], "key")
        self.assertEqual(events_by_id["req-a"]["application_source"], "request")
        self.assertIsNone(events_by_id["req-a"]["tool_source"])
        self.assertIsNone(events_by_id["req-b"]["project_source"], "无归属时来源为 null")
        self.assertEqual(events_by_id["req-c"]["project_source"], "request")
        self.assertEqual(events_by_id["req-c"]["application_source"], "key")
        self.assertEqual(events_by_id["req-c"]["tool_source"], "key")
        self.assertIsNone(events_by_id["req-aa"]["project_source"])

        # 状态类别与具体状态码
        cases = {
            "5xx": (["req-d", "req-c"], 2, 0),
            "4xx": (["req-b"], 0, 1),
            "2xx": (["req-aa", "req-a"], 0, 0),
            "500": (["req-c"], 0, 0),
            "401": (["req-b"], 0, 1),
        }
        for status, (ids, failed, rejected) in cases.items():
            filtered = chat_tools.dispatch(
                "usage_events", {"from": W_FROM, "to": W_TO, "status": status}, role="platform_admin"
            )
            self.assertTrue(filtered.get("ok"), (status, filtered))
            self.assertEqual([row["request_id"] for row in filtered["events"]], ids, status)
            self.assertEqual(filtered["total"], len(ids), status)
            self.assertEqual(filtered["failed"], failed, status)
            self.assertEqual(filtered["rejected"], rejected, status)

        for bad_status in ("3xx", "1xx", "weird", "200 OK"):
            bad = chat_tools.dispatch("usage_events", {"status": bad_status}, role="platform_admin")
            self.assertFalse(bad.get("ok"), (bad_status, bad))
            self.assertRegex(str(bad.get("error") or ""), r"[\u4e00-\u9fff]", bad_status)

        # 请求编号定位与非法值
        by_request = chat_tools.dispatch(
            "usage_events", {"from": W_FROM, "to": W_TO, "request_id": "req-b"}, role="platform_admin"
        )
        self.assertTrue(by_request.get("ok"), by_request)
        self.assertEqual([row["request_id"] for row in by_request["events"]], ["req-b"])
        self.assertEqual(by_request["total"], 1)
        self.assertEqual(by_request["rejected"], 1)
        unknown = chat_tools.dispatch(
            "usage_events", {"from": W_FROM, "to": W_TO, "request_id": "req-zzz"}, role="platform_admin"
        )
        self.assertTrue(unknown.get("ok"), unknown)
        self.assertEqual(unknown["events"], [])
        self.assertEqual(unknown["total"], 0)
        for bad_request in ("bad id!", "x" * 129):
            bad = chat_tools.dispatch("usage_events", {"request_id": bad_request}, role="platform_admin")
            self.assertFalse(bad.get("ok"), bad_request)
            self.assertRegex(str(bad.get("error") or ""), r"[\u4e00-\u9fff]")

        # 日期范围闭开区间与优先于小时窗
        ranged = chat_tools.dispatch(
            "usage_events",
            {"from": "2026-12-20T02:00:00Z", "to": "2026-12-21T00:00:00Z"},
            role="platform_admin",
        )
        self.assertTrue(ranged.get("ok"), ranged)
        self.assertEqual([row["request_id"] for row in ranged["events"]], ["req-c", "req-b"])
        self.assertEqual(ranged["total"], 2)
        priority = chat_tools.dispatch(
            "usage_events", {"from": W_FROM, "to": W_TO, "hours": 1}, role="platform_admin"
        )
        self.assertTrue(priority.get("ok"), priority)
        self.assertEqual(priority["total"], 5, "给了 from/to 时优先于小时窗")
        recent = chat_tools.dispatch("usage_events", {"hours": 1}, role="platform_admin")
        self.assertTrue(recent.get("ok"), recent)
        self.assertEqual([row["request_id"] for row in recent["events"]], ["req-now"])

        # 分页与越界校验
        paged = chat_tools.dispatch(
            "usage_events", {"from": W_FROM, "to": W_TO, "limit": 2, "offset": 1}, role="platform_admin"
        )
        self.assertTrue(paged.get("ok"), paged)
        self.assertEqual([row["request_id"] for row in paged["events"]], ["req-d", "req-c"])
        self.assertEqual((paged["total"], paged["returned"], paged["limit"], paged["offset"]), (5, 2, 2, 1))
        last_page = chat_tools.dispatch(
            "usage_events", {"from": W_FROM, "to": W_TO, "limit": 2, "offset": 4}, role="platform_admin"
        )
        self.assertTrue(last_page.get("ok"), last_page)
        self.assertEqual([row["request_id"] for row in last_page["events"]], ["req-a"])
        beyond = chat_tools.dispatch(
            "usage_events", {"from": W_FROM, "to": W_TO, "offset": 10}, role="platform_admin"
        )
        self.assertTrue(beyond.get("ok"), beyond)
        self.assertEqual((beyond["events"], beyond["total"], beyond["returned"]), ([], 5, 0))
        for bad_args in (
            {"from": W_FROM, "to": W_TO, "limit": 0},
            {"from": W_FROM, "to": W_TO, "limit": 501},
            {"from": W_FROM, "to": W_TO, "limit": "abc"},
            {"from": W_FROM, "to": W_TO, "offset": -1},
            {"from": W_FROM, "to": W_TO, "offset": "abc"},
        ):
            bad = chat_tools.dispatch("usage_events", bad_args, role="platform_admin")
            self.assertFalse(bad.get("ok"), bad_args)
            self.assertRegex(str(bad.get("error") or ""), r"[\u4e00-\u9fff]", bad_args)

        # 旧参数语义保留
        legacy = chat_tools.dispatch(
            "usage_events",
            {
                "window_hours": 24, "org_id": "org-a", "key_id": "k1",
                "model": "m-alpha", "status": "500", "limit": 10,
            },
            role="platform_admin",
        )
        self.assertTrue(legacy.get("ok"), legacy)
        self.assertEqual([row["request_id"] for row in legacy["events"]], ["req-now"])

        # 与页面接口同筛选逐项一致
        combos = [
            {"from": W_FROM, "to": W_TO, "limit": 50, "offset": 0, "status": "2xx"},
            {"from": W_FROM, "to": W_TO, "limit": 2, "offset": 1},
            {"from": W_FROM, "to": W_TO, "status": "5xx"},
            {"from": W_FROM, "to": W_TO, "request_id": "req-b"},
        ]
        for args in combos:
            tool = chat_tools.dispatch("usage_events", args, role="platform_admin")
            self.assertTrue(tool.get("ok"), (args, tool))
            api = await self.client.get("/api/usage/events", params=args)
            self.assertEqual(api.status_code, 200, (args, api.text))
            page = api.json()
            self.assertEqual(tool["events"], page["rows"], args)
            for key in ("total", "failed", "rejected", "tokens_in", "tokens_out", "limit", "offset"):
                self.assertEqual(tool[key], page[key], (args, key))

    async def test_tool_usage_events_fails_closed_on_missing_columns_or_unreadable_db(self) -> None:
        missing = Path(self.tmp.name) / "bad_usage.db"
        conn = sqlite3.connect(missing)
        conn.executescript(
            "CREATE TABLE usage_events (request_id TEXT, ts TEXT, org_id TEXT, virtual_key_id TEXT, "
            "model TEXT, tokens_in INTEGER, tokens_out INTEGER, latency_ms INTEGER);"
            "INSERT INTO usage_events VALUES ('req-old-db','2026-12-20T00:00:00Z','org-a','k1','m-alpha',1,2,3);"
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "USAGE_DB", str(missing)):
            result = chat_tools.dispatch("usage_events", {"limit": 5}, role="platform_admin")
        self.assertFalse(result.get("ok"), f"缺列必须失败关闭，不能拼部分字段：{result}")
        self.assertIn("用量", str(result.get("error")))
        self.assertFalse(result.get("events"))

        with mock.patch.object(main, "USAGE_DB", ""):
            unconfigured = chat_tools.dispatch("usage_events", {"limit": 5}, role="platform_admin")
        self.assertFalse(unconfigured.get("ok"), unconfigured)
        self.assertIn("用量", str(unconfigured.get("error")))

        with mock.patch.object(main, "USAGE_DB", str(Path(self.tmp.name) / "missing.db")):
            absent = chat_tools.dispatch("usage_events", {"limit": 5}, role="platform_admin")
        self.assertFalse(absent.get("ok"), absent)
        self.assertIn("用量", str(absent.get("error")))

    async def test_tool_usage_events_uses_session_scope_for_restricted_scope(self) -> None:
        direct = chat_tools.dispatch("usage_events", {"from": W_FROM, "to": W_TO}, role="platform_admin")
        self.assertTrue(direct.get("ok"), direct)
        self.assertIn("req-b", {row["request_id"] for row in direct["events"]}, "不传上下文的直接调用保持全量")

        scope_calls: list = []

        def fake_scope(*args, **kwargs):
            for value in list(args) + list(kwargs.values()):
                if isinstance(value, dict) and value.get("account_id"):
                    scope_calls.append(value)
            return {
                "unrestricted": False,
                "org_id": "org-a",
                "org_ids": ["org-a"],
                "projects": None,
                "role": "org_member",
                "admin_org_ids": ["org-a"],
            }

        ask_state = {"round": 0}

        async def fake_ask(messages, allow_tools=True, role=None):
            ask_state["round"] += 1
            if ask_state["round"] == 1:
                yield "tool_calls", [
                    {
                        "id": "call-1",
                        "name": "usage_events",
                        "arguments": json.dumps({"from": W_FROM, "to": W_TO}),
                    }
                ]
            else:
                yield "text", "已查询用量事件"
            yield "done", None

        with mock.patch.object(main.bindings_module, "scope_for_ctx", side_effect=fake_scope), \
                mock.patch.object(chat_routes, "_ask_model", fake_ask):
            resp = await self.client.post("/api/chat", json={"message": "按日期查用量事件"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(
            any(isinstance(ctx, dict) and ctx.get("account_id") == self.ctx["account_id"] for ctx in scope_calls),
            f"usage_events 应把会话上下文传给 scope_for_ctx：{scope_calls}",
        )
        calls = self._logged_tool_calls()
        usage_calls = [item for item in calls if item.get("name") == "usage_events"]
        self.assertTrue(usage_calls, calls)
        result = usage_calls[0]["result"]
        self.assertTrue(result.get("ok"), result)
        ids = [row["request_id"] for row in result["events"]]
        self.assertEqual(ids, ["req-aa", "req-d", "req-c", "req-a"])
        self.assertEqual(result["total"], 4)

    async def test_chat_role_tool_visibility_and_page_permissions_unchanged(self) -> None:
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("list_alerts"), "config.read")
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("usage_events"), "usage.events.read")
        self.assertEqual(perm.classify_route("GET", "/api/alerts"), ("action", "config.read"))
        self.assertEqual(perm.classify_route("GET", "/api/usage/events"), ("action", "usage.events.read"))

        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.role = role
            events_allowed = role != "cost_admin"
            self.assertTrue(chat_routes._tool_allowed(role, "list_alerts", {}), role)
            self.assertEqual(chat_routes._tool_allowed(role, "usage_events", {}), events_allowed, role)
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertIn("list_alerts", names, role)
            self.assertEqual("usage_events" in names, events_allowed, role)

            alerts_resp = await self.client.get("/api/alerts?limit=5")
            self.assertEqual(alerts_resp.status_code, 200, (role, alerts_resp.text))
            alerts_tool = chat_routes.run_tool("list_alerts", {"limit": 5}, role=role)
            self.assertTrue(alerts_tool.get("ok"), (role, alerts_tool))
            self.assertEqual(
                {item["id"] for item in alerts_tool["rules"]},
                {item["id"] for item in alerts_resp.json()["rules"]},
                role,
            )

            events_resp = await self.client.get(
                "/api/usage/events", params={"from": W_FROM, "to": W_TO}
            )
            if events_allowed:
                self.assertEqual(events_resp.status_code, 200, (role, events_resp.text))
                page_ids = [row["request_id"] for row in events_resp.json()["rows"]]
                tool = chat_routes.run_tool(
                    "usage_events", {"from": W_FROM, "to": W_TO}, role=role
                )
                self.assertTrue(tool.get("ok"), (role, tool))
                self.assertEqual([row["request_id"] for row in tool["events"]], page_ids, role)
            else:
                self.assertEqual(events_resp.status_code, 403, (role, events_resp.text))
                denied = chat_routes.run_tool(
                    "usage_events", {"from": W_FROM, "to": W_TO}, role=role
                )
                self.assertFalse(denied.get("ok"), role)
                self.assertIn("权限", str(denied.get("error") or ""))

        self.role = "internal_member"
        for name in ("list_alerts", "usage_events"):
            self.assertFalse(chat_routes._tool_allowed("internal_member", name, {}), name)
            denied = chat_routes.run_tool(name, {}, role="internal_member")
            self.assertFalse(denied.get("ok"), name)
            self.assertIn("权限", str(denied.get("error") or ""))
        self.assertEqual((await self.client.get("/api/chat/info")).status_code, 403)
        self.assertEqual((await self.client.get("/api/alerts")).status_code, 403)
        self.assertEqual((await self.client.get("/api/usage/events")).status_code, 403)

    def test_existing_quota_model_group_health_unpriced_tools_unchanged(self) -> None:
        expectations = (
            ("list_quotas", "usage.summary.read"),
            ("list_model_groups", "config.read"),
            ("usage_health", "system.read"),
            ("usage_unpriced", "usage.summary.read"),
        )
        for name, action in expectations:
            self.assertEqual(perm.READ_TOOL_ACTIONS.get(name), action, name)
            for role in perm.INTERNAL_ROLES:
                self.assertTrue(chat_routes._tool_allowed(role, name, {}), (role, name))
            self.assertFalse(chat_routes._tool_allowed("internal_member", name, {}), name)
            denied = chat_routes.run_tool(name, {}, role="internal_member")
            self.assertFalse(denied.get("ok"), name)
            self.assertIn("权限", str(denied.get("error") or ""))

        declared_names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.DECLARATIONS))
        self.assertEqual(len(chat_tools.DECLARATIONS), len(perm.READ_TOOL_ACTIONS))
        self.assertEqual({item["name"] for item in chat_tools.READ_TOOLS}, set(declared_names))
        self.assertEqual(len(declared_names), len(set(declared_names)))
        self.assertEqual({item["name"] for item in chat_tools.DECLARATIONS}, set(perm.READ_TOOL_ACTIONS))
        declaration = {item["name"]: item for item in chat_tools.DECLARATIONS}
        self.assertEqual(set(declaration["list_quotas"]["properties"]), set())
        self.assertEqual(set(declaration["list_model_groups"]["properties"]), set())
        self.assertEqual(set(declaration["usage_health"]["properties"]), set())
        self.assertEqual(
            set(declaration["usage_unpriced"]["properties"]),
            {"window_days", "window_hours", "group_by", "reason", "limit"},
        )

        policies = [
            {
                "scope_kind": "org", "scope_id": "org-a", "period": "month",
                "max_requests": 10, "max_tokens": None, "max_amount_micros": None,
                "rpm": 1, "tpm": 2, "concurrency": 1, "limit_mode": "hard",
                "overage_action": "block", "used_percent": 20, "remaining": 80,
                "over_by": 0, "usage": {"calls": 2},
            }
        ]
        with mock.patch("server.system.catalog_governance.read_quotas", return_value=policies):
            quotas = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(quotas.get("ok"), quotas)
        self.assertEqual(quotas["policies"][0]["scope_id"], "org-a")
        self.assertEqual(quotas["policies"][0]["max_requests"], 10)

        groups = [
            {
                "id": "mg-chat", "display_name": "聊天", "published": True,
                "visibility_mode": "all", "visible_orgs": [], "sort_strategy": "priority",
                "endpoint_count": 2,
            }
        ]
        with mock.patch("server.system.catalog_governance.read_model_groups", return_value=groups):
            model_groups = chat_tools.dispatch("list_model_groups", {})
        self.assertTrue(model_groups.get("ok"), model_groups)
        self.assertEqual(model_groups["model_groups"][0]["id"], "mg-chat")

        health_body = {
            "sink": "sqlite",
            "queue": {
                "capacity": 100, "queued": 1, "dropped": 0, "dropped_closed": 0,
                "missing_model": 0, "attribution_discards": 0,
            },
            "write": {"count": 2, "failed": 0, "last_ms": 1, "max_ms": 2},
        }
        with mock.patch.object(chat_tools, "_gateway_json", return_value=(health_body, None)), \
                mock.patch.object(main, "usage_db_health", return_value={"ok": True, "size_bytes": 1}):
            health = chat_tools.dispatch("usage_health", {})
        self.assertTrue(health.get("ok"), health)
        self.assertEqual(health["gateway"]["queue"]["capacity"], 100)
        self.assertEqual(health["gateway"]["write"]["max_ms"], 2)

        with mock.patch(
            "server.system.catalog_governance.unpriced_breakdown",
            return_value={"totals": {"calls": 0}, "rows": []},
        ):
            unpriced = chat_tools.dispatch("usage_unpriced", {"window_days": 1})
        self.assertTrue(unpriced.get("ok"), unpriced)
        self.assertEqual(unpriced["totals"], {"calls": 0})


if __name__ == "__main__":
    unittest.main()
