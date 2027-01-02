"""#279 用量事件上游尝试次数与半开探测结果：管理面接口与对话只读工具测试。

覆盖：
- `/api/usage/events` 与 `/api/usage/events/by-request/{id}` 返回固定列（含 #352 追加的 `mcp_tool_calls`、`mcp_rounds`、`upstream_attempts`、`circuit_probe`，
  以及 #98 末尾追加的 `project_source`、`application_source`、`tool_source`）；
- 未迁移老库缺列时按 `null` 输出新字段，不把缺失当 0、不伪造探测类别与归属来源；
- 对话 `usage_events` 只读工具返回同名字段并更新工具说明；
- 新字段只含整数次数、固定枚举与归属来源，不含内容类字段。
"""

from __future__ import annotations

import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth.store import AuthStore
from server.chat import tools as chat_tools

LEGACY_COLUMNS = [
    "request_id",
    "ts",
    "org_id",
    "org_kind",
    "subject_kind",
    "subject_id",
    "virtual_key_id",
    "project_id",
    "application_id",
    "tool_id",
    "model",
    "endpoint_id",
    "status_code",
    "tokens_in",
    "tokens_out",
    "cached_tokens",
    "usage_state",
    "latency_ms",
    "ttft_ms",
]

EXPECTED_COLUMNS = LEGACY_COLUMNS + [
    "mcp_tool_calls",
    "mcp_rounds",
    "upstream_attempts",
    "circuit_probe",
    "project_source",
    "application_source",
    "tool_source",
    "key_type",
    "key_project_id",
]

PROBE_VALUES = {"recovered", "unrecovered", "reopened"}
SOURCE_VALUES = {None, "key", "request"}
KEY_TYPES = {"personal", "team_member", "team", "service_account", "agent"}


def _create_usage_db(path: Path, with_new_columns: bool) -> None:
    conn = sqlite3.connect(path)
    extra = (
        ", mcp_tool_calls INTEGER, mcp_rounds INTEGER, upstream_attempts INTEGER, circuit_probe TEXT, "
        "project_source TEXT, application_source TEXT, tool_source TEXT, "
        "key_type TEXT, key_project_id TEXT"
        if with_new_columns
        else ""
    )
    conn.executescript(
        f"""
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE usage_daily (
            day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
            virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER,
            calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER,
            cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT
        );
        CREATE TABLE usage_events (
            request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT,
            subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT,
            tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER,
            tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
            usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER{extra}
        );
        CREATE TABLE rejected_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
            status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT, client_id TEXT,
            detail TEXT
        );
        """
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not with_new_columns:
        conn.execute(
            f"INSERT INTO usage_events ({', '.join(LEGACY_COLUMNS)}) VALUES ({','.join('?' * len(LEGACY_COLUMNS))})",
            (
                "req-old-legacy",
                now,
                "org-a",
                "internal",
                "person",
                "sub-a",
                "k1",
                "p1",
                "app1",
                "tool1",
                "deepseek-v4",
                "e1",
                200,
                10,
                5,
                0,
                "captured",
                900,
                120,
            ),
        )
    if with_new_columns:
        rows = [
            ("req-new-probe", now, 200, 2, "recovered", 10, 5, "request", "key", None, "personal", "p-key-1"),
            ("req-new-zero", now, 503, 0, None, None, None, None, None, None, "team", None),
            ("req-new-unrecovered", now, 200, 1, "unrecovered", 3, 4, "key", "key", "request", "service_account", "p-key-3"),
            ("req-new-reopened", now, 502, 1, "reopened", None, None, "request", None, "key", "agent", "p-key-4"),
        ]
        for (
            request_id,
            ts,
            status,
            attempts,
            probe,
            tokens_in,
            tokens_out,
            project_source,
            application_source,
            tool_source,
            key_type,
            key_project_id,
        ) in rows:
            conn.execute(
                "INSERT INTO usage_events (request_id, ts, org_id, org_kind, subject_kind, "
                "subject_id, virtual_key_id, project_id, application_id, tool_id, model, "
                "endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, "
                "latency_ms, ttft_ms, mcp_tool_calls, mcp_rounds, upstream_attempts, circuit_probe, "
                "project_source, application_source, tool_source, key_type, key_project_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    ts,
                    "org-a",
                    "internal",
                    "person",
                    "sub-a",
                    "k1",
                    "p1",
                    "app1",
                    "tool1",
                    "deepseek-v4",
                    "e1",
                    status,
                    tokens_in,
                    tokens_out,
                    0,
                    "captured" if tokens_in is not None else "not_captured",
                    900,
                    120,
                    None,
                    None,
                    attempts,
                    probe,
                    project_source,
                    application_source,
                    tool_source,
                    key_type,
                    key_project_id,
                ),
            )
    conn.commit()
    conn.close()


class UsageEventObservabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.usage_new = root / "usage-new.db"
        self.usage_legacy = root / "usage-legacy.db"
        AuthStore(self.admin).initialize()
        _create_usage_db(self.usage_new, with_new_columns=True)
        _create_usage_db(self.usage_legacy, with_new_columns=False)
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
            "must_change_password": False,
        }
        scope = {
            "unrestricted": True,
            "org_ids": None,
            "projects": None,
            "role": "platform_admin",
        }
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "USAGE_DB", str(self.usage_new)),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
            mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scope),
            mock.patch.object(
                main.catalog_governance_module,
                "estimate_usage_cost",
                return_value=None,
            ),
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

    async def test_usage_events_list_returns_attempts_and_probe_in_fixed_columns(self):
        response = await self.client.get("/api/usage/events?hours=24&limit=50")
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row["request_id"]: row for row in response.json()["rows"]}
        self.assertEqual(
            set(rows),
            {"req-new-probe", "req-new-zero", "req-new-unrecovered", "req-new-reopened"},
        )
        for row in rows.values():
            self.assertEqual(list(row.keys()), EXPECTED_COLUMNS, "固定列形状与顺序不变，新列在末尾")
            attempts = row["upstream_attempts"]
            self.assertTrue(
                attempts is None or (isinstance(attempts, int) and not isinstance(attempts, bool)),
                f"upstream_attempts 只能是整数或 null: {row}",
            )
            probe = row["circuit_probe"]
            self.assertTrue(probe is None or probe in PROBE_VALUES, f"探测类别只能是固定枚举: {row}")
            for name in ("project_source", "application_source", "tool_source"):
                self.assertIn(row[name], SOURCE_VALUES, f"{name} 只能是 key / request / null: {row}")
            self.assertIn(row["key_type"], KEY_TYPES, f"key_type 只能是固定五类之一: {row}")
        self.assertEqual(rows["req-new-probe"]["upstream_attempts"], 2)
        self.assertEqual(rows["req-new-probe"]["circuit_probe"], "recovered")
        self.assertEqual(rows["req-new-probe"]["project_source"], "request")
        self.assertEqual(rows["req-new-probe"]["application_source"], "key")
        self.assertIsNone(rows["req-new-probe"]["tool_source"])
        self.assertEqual(rows["req-new-probe"]["key_type"], "personal")
        self.assertEqual(rows["req-new-probe"]["key_project_id"], "p-key-1")
        self.assertEqual(rows["req-new-zero"]["key_type"], "team")
        self.assertIsNone(rows["req-new-zero"]["key_project_id"])
        self.assertEqual(rows["req-new-unrecovered"]["key_type"], "service_account")
        self.assertEqual(rows["req-new-unrecovered"]["key_project_id"], "p-key-3")
        self.assertEqual(rows["req-new-reopened"]["key_type"], "agent")
        self.assertEqual(rows["req-new-reopened"]["key_project_id"], "p-key-4")
        self.assertIsNone(rows["req-new-zero"]["project_source"])
        self.assertEqual(rows["req-new-unrecovered"]["project_source"], "key")
        self.assertEqual(rows["req-new-unrecovered"]["tool_source"], "request")
        self.assertEqual(rows["req-new-reopened"]["application_source"], None)
        self.assertEqual(rows["req-new-reopened"]["tool_source"], "key")
        self.assertEqual(rows["req-new-zero"]["upstream_attempts"], 0, "真实 0 次不得变成 null")
        self.assertIsNone(rows["req-new-zero"]["circuit_probe"])
        self.assertEqual(rows["req-new-unrecovered"]["circuit_probe"], "unrecovered")
        self.assertEqual(rows["req-new-reopened"]["circuit_probe"], "reopened")
        self.assertFalse(
            any(
                name in ("prompt", "body", "content", "message", "authorization")
                for name in rows["req-new-probe"].keys()
            ),
            "新字段只能是次数、类别与归属来源，不得出现内容类字段",
        )

    async def test_by_request_returns_attempts_and_probe(self):
        probe = await self.client.get("/api/usage/events/by-request/req-new-probe")
        self.assertEqual(probe.status_code, 200, probe.text)
        event = probe.json()["event"]
        self.assertIsNotNone(event)
        self.assertEqual(list(event.keys()), EXPECTED_COLUMNS)
        self.assertEqual(event["upstream_attempts"], 2)
        self.assertEqual(event["circuit_probe"], "recovered")
        self.assertEqual(event["project_source"], "request")
        self.assertEqual(event["application_source"], "key")
        self.assertIsNone(event["tool_source"])
        self.assertEqual(event["key_type"], "personal")
        self.assertEqual(event["key_project_id"], "p-key-1")

        zero = await self.client.get("/api/usage/events/by-request/req-new-zero")
        self.assertEqual(zero.status_code, 200, zero.text)
        zero_event = zero.json()["event"]
        self.assertEqual(zero_event["upstream_attempts"], 0)
        self.assertIsNone(zero_event["circuit_probe"])
        self.assertIsNone(zero_event["project_source"])
        self.assertEqual(zero_event["key_type"], "team")
        self.assertIsNone(zero_event["key_project_id"])

        reopened = await self.client.get("/api/usage/events/by-request/req-new-reopened")
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json()["event"]["circuit_probe"], "reopened")

    async def test_legacy_db_without_new_columns_returns_null_not_zero(self):
        with mock.patch.object(main, "USAGE_DB", str(self.usage_legacy)):
            response = await self.client.get("/api/usage/events?hours=24&limit=20")
            self.assertEqual(response.status_code, 200, response.text)
            rows = response.json()["rows"]
            self.assertEqual([row["request_id"] for row in rows], ["req-old-legacy"])
            row = rows[0]
            self.assertEqual(list(row.keys()), EXPECTED_COLUMNS, "缺列也保持固定列形状")
            self.assertIsNone(row["upstream_attempts"], "历史缺失必须是 null，不能当 0")
            self.assertIsNone(row["circuit_probe"], "历史缺失不得伪造探测类别")
            for name in ("project_source", "application_source", "tool_source"):
                self.assertIsNone(row[name], f"老库缺 {name} 列必须按 null 返回，不得伪造归属来源")
            self.assertIsNone(row["key_type"], "老库缺 key_type 列必须按 null 返回，不得猜类别")
            self.assertIsNone(row["key_project_id"], "老库缺 key_project_id 列必须按 null 返回")

            by_request = await self.client.get("/api/usage/events/by-request/req-old-legacy")
            self.assertEqual(by_request.status_code, 200, by_request.text)
            event = by_request.json()["event"]
            self.assertEqual(list(event.keys()), EXPECTED_COLUMNS)
            self.assertIsNone(event["upstream_attempts"])
            self.assertIsNone(event["circuit_probe"])
            self.assertIsNone(event["project_source"])
            self.assertIsNone(event["application_source"])
            self.assertIsNone(event["tool_source"])
            self.assertIsNone(event["key_type"])
            self.assertIsNone(event["key_project_id"])

    async def test_chat_usage_events_tool_returns_new_fields_and_updated_description(self):
        result = chat_tools.tool_usage_events({"window_hours": 24, "limit": 10})
        self.assertTrue(result.get("ok"), result)
        rows = {row["request_id"]: row for row in result["events"]}
        self.assertIn("req-new-probe", rows)
        probe = rows["req-new-probe"]
        self.assertEqual(probe["upstream_attempts"], 2)
        self.assertEqual(probe["circuit_probe"], "recovered")
        self.assertEqual(probe["project_source"], "request")
        self.assertEqual(probe["application_source"], "key")
        self.assertIsNone(probe["tool_source"])
        self.assertEqual(probe["key_type"], "personal")
        self.assertEqual(probe["key_project_id"], "p-key-1")
        zero = rows["req-new-zero"]
        self.assertEqual(zero["upstream_attempts"], 0)
        self.assertIsNone(zero["circuit_probe"])
        self.assertEqual(zero["key_type"], "team")
        self.assertIsNone(zero["key_project_id"])

        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        usage_events = declarations["usage_events"]
        description = " ".join(
            str(usage_events.get(key, "")) for key in ("summary", "description")
        )
        self.assertIn("尝试", description, "工具说明应写明返回上游尝试次数")
        self.assertIn("探测", description, "工具说明应写明返回半开探测结果")
        self.assertIn("来源", description, "工具说明应写明返回归属来源")


if __name__ == "__main__":
    unittest.main()
