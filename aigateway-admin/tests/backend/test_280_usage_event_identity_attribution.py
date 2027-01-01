"""#280 每把 key 都能认出调用者：管理面共享读取面、旧库与对话只读工具测试。

覆盖：
- `/api/usage/events` 与 `/api/usage/events/by-request/{id}` 固定列末尾追加 `key_type`、`key_project_id`
  （在既有 `tool_source` 之后），五类归属类别与项目组合逐字段可见；
- 老用量库缺这两列时按 `null` 输出，既有列顺序、来源与身份字段不丢；
- 对话 `usage_events` 只读工具返回同名字段并更新说明；A2UI 表按同一口径显示归属类别与两个项目字段；
- 历史守卫：既有固定列前缀与顺序不变、不新增 `request_project_id`/`key_application_id`/`key_tool_id`、
  不出现凭据或内容类字段；`usage.events.read` 权限动作不变。

只改测试与夹具，不改产品运行代码。设计：docs/design/280-每把key都能认出调用者.md。
"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools

# 固定窗口：全部用显式 from/to 查询，不依赖当前时间。
W_FROM = "2026-12-10T00:00:00Z"
W_TO = "2026-12-10T02:00:00Z"

# 固定列契约前缀（#352/#279/#98 已合入）与本议题末尾追加的两列；
# 数字来自确认项 C-4：只在 tool_source 之后追加 key_type、key_project_id。
BASE_COLUMNS = [
    "request_id", "ts", "org_id", "org_kind", "subject_kind", "subject_id", "virtual_key_id",
    "project_id", "application_id", "tool_id", "model", "endpoint_id", "status_code",
    "tokens_in", "tokens_out", "cached_tokens", "usage_state", "latency_ms", "ttft_ms",
    "mcp_tool_calls", "mcp_rounds", "upstream_attempts", "circuit_probe",
    "project_source", "application_source", "tool_source",
]
EXPECTED_COLUMNS = BASE_COLUMNS + ["key_type", "key_project_id"]

KEY_TYPES = ("personal", "team_member", "team", "service_account", "agent")
KEY_TYPE_TEXT = {
    "personal": "个人",
    "team_member": "团队成员",
    "team": "团队",
    "service_account": "服务账号",
    "agent": "Agent",
}
FORBIDDEN_FIELDS = (
    "request_project_id",
    "key_application_id",
    "key_tool_id",
    "authorization",
    "key_hash",
    "prompt",
    "body",
    "content",
)

# 五个归属类别行 + 四个项目组合行；同一固定窗口供列表查询使用。
NEW_ROWS = [
    # request_id, ts, org_id, org_kind, subject_kind, subject_id, virtual_key_id,
    # project_id, project_source, application_id, application_source, tool_id, tool_source,
    # model, status_code, tokens_in, tokens_out, user_id, team_id, agent_id,
    # key_type, key_project_id
    ("req-personal", "2026-12-10T00:00:01Z", "o1", "internal", "person", "u1", "k-personal",
     "p-key-personal", "key", None, None, None, None, "m1", 200, 10, 5, "u1", None, None,
     "personal", "p-key-personal"),
    ("req-team-member", "2026-12-10T00:00:02Z", "o1", "internal", "person", "u1", "k-team-member",
     "p-key-tm", "key", None, None, None, None, "m1", 200, 10, 5, "u1", "tm1", None,
     "team_member", "p-key-tm"),
    ("req-team", "2026-12-10T00:00:03Z", "o1", "internal", "team", "tm1", "k-team",
     "p-key-team", "key", None, None, None, None, "m1", 200, 10, 5, None, "tm1", None,
     "team", "p-key-team"),
    ("req-service-account", "2026-12-10T00:00:04Z", "o1", "internal", "team", "tm1", "k-service-account",
     "p-key-sa", "key", None, None, None, None, "m1", 200, 10, 5, None, "tm1", None,
     "service_account", "p-key-sa"),
    ("req-agent", "2026-12-10T00:00:05Z", "o2", "external", "agent", "a1", "k-agent",
     "p-key-agent", "key", None, None, None, None, "m1", 200, 10, 5, None, None, "a1",
     "agent", "p-key-agent"),
    ("req-proj-override", "2026-12-10T00:00:06Z", "o1", "internal", "person", "u1", "k-override",
     "p-req", "request", "app-key", "key", "tool-key", "key", "m1", 200, 10, 5, "u1", None, None,
     "personal", "p-key"),
    ("req-proj-nokey", "2026-12-10T00:00:07Z", "o1", "internal", "person", "u1", "k-nokey",
     "p-req", "request", None, None, None, None, "m1", 200, 10, 5, "u1", None, None,
     "personal", None),
    ("req-proj-none", "2026-12-10T00:00:08Z", "o1", "internal", "person", "u1", "k-none",
     None, None, None, None, None, None, "m1", 200, 10, 5, "u1", None, None,
     "personal", None),
    ("req-proj-keyonly", "2026-12-10T00:00:09Z", "o1", "internal", "person", "u1", "k-keyonly",
     "p-key", "key", None, None, None, None, "m1", 200, 10, 5, "u1", None, None,
     "personal", "p-key"),
]

LEGACY_COLUMNS = BASE_COLUMNS


def _create_usage_db(path: Path, *, with_key_columns: bool) -> None:
    conn = sqlite3.connect(path)
    key_ddl = ", key_type TEXT, key_project_id TEXT" if with_key_columns else ""
    conn.executescript(
        f"""
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE usage_daily (
            day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
            virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER,
            calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER,
            cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT, user_id TEXT, team_id TEXT, agent_id TEXT
        );
        CREATE TABLE usage_events (
            request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT,
            subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT,
            tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER,
            tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
            usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER,
            tenant_id TEXT, mcp_tool_calls INTEGER, mcp_rounds INTEGER,
            upstream_attempts INTEGER, circuit_probe TEXT,
            project_source TEXT, application_source TEXT, tool_source TEXT,
            user_id TEXT, team_id TEXT, agent_id TEXT{key_ddl}
        );
        CREATE TABLE rejected_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
            status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT, client_id TEXT,
            detail TEXT
        );
        """
    )
    if with_key_columns:
        cols = [
            "request_id", "ts", "org_id", "org_kind", "subject_kind", "subject_id",
            "virtual_key_id", "project_id", "project_source", "application_id",
            "application_source", "tool_id", "tool_source", "model", "status_code",
            "tokens_in", "tokens_out", "cached_tokens", "usage_state", "latency_ms",
            "ttft_ms", "tenant_id", "mcp_tool_calls", "mcp_rounds", "upstream_attempts",
            "circuit_probe", "user_id", "team_id", "agent_id", "key_type", "key_project_id",
        ]
        for row in NEW_ROWS:
            (
                request_id, ts, org_id, org_kind, subject_kind, subject_id, virtual_key_id,
                project_id, project_source, application_id, application_source, tool_id,
                tool_source, model, status_code, tokens_in, tokens_out, user_id, team_id,
                agent_id, key_type, key_project_id,
            ) = row
            conn.execute(
                f"INSERT INTO usage_events ({', '.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})",
                (
                    request_id, ts, org_id, org_kind, subject_kind, subject_id, virtual_key_id,
                    project_id, project_source, application_id, application_source, tool_id,
                    tool_source, model, status_code, tokens_in, tokens_out, 0, "captured", 900,
                    120, "t1", None, None, 1, None, user_id, team_id, agent_id, key_type,
                    key_project_id,
                ),
            )
    else:
        legacy_cols = [
            "request_id", "ts", "org_id", "org_kind", "subject_kind", "subject_id",
            "virtual_key_id", "project_id", "project_source", "application_id",
            "application_source", "tool_id", "tool_source", "model", "status_code",
            "tokens_in", "tokens_out", "cached_tokens", "usage_state", "latency_ms",
            "ttft_ms", "tenant_id", "user_id", "team_id", "agent_id",
        ]
        conn.execute(
            f"INSERT INTO usage_events ({', '.join(legacy_cols)}) "
            f"VALUES ({','.join('?' * len(legacy_cols))})",
            (
                "req-old-2025", "2026-12-10T00:00:30Z", "o1", "internal", "person", "u1",
                "k-old", "p-old", "key", None, None, None, None, "m1", 200, 10, 5, 0,
                "captured", 900, 120, "t1", "u1", None, None,
            ),
        )
    conn.commit()
    conn.close()


class UsageEventIdentityReadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.usage_new = root / "usage-new.db"
        self.usage_legacy = root / "usage-legacy.db"
        AuthStore(self.admin).initialize()
        _create_usage_db(self.usage_new, with_key_columns=True)
        _create_usage_db(self.usage_legacy, with_key_columns=False)
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-280",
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

    async def test_usage_events_list_returns_key_type_and_key_project_in_fixed_columns(self):
        response = await self.client.get(
            "/api/usage/events", params={"from": W_FROM, "to": W_TO, "limit": 50, "offset": 0}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["total"], len(NEW_ROWS))
        rows = {row["request_id"]: row for row in body["rows"]}
        self.assertEqual(set(rows), {row[0] for row in NEW_ROWS})
        for row in rows.values():
            self.assertEqual(
                list(row.keys()),
                EXPECTED_COLUMNS,
                "固定列形状与顺序不变，key_type / key_project_id 在 tool_source 之后末尾追加",
            )
            self.assertIn(row["key_type"], (None, *KEY_TYPES), f"key_type 只能是固定五值或 null: {row}")
            for name in FORBIDDEN_FIELDS:
                self.assertNotIn(name, row, f"固定列不得出现 {name}")

        # 五类归属可区分；团队与服务账号 subject_kind 同为 team，但 key_type 不混。
        self.assertEqual(
            [rows[f"req-{name.replace('_', '-')}"]["key_type"] for name in KEY_TYPES],
            list(KEY_TYPES),
        )
        expected_identity = {
            "req-personal": ("person", "u1", "o1", "internal", "t1", "u1", None, None),
            "req-team-member": ("person", "u1", "o1", "internal", "t1", "u1", "tm1", None),
            "req-team": ("team", "tm1", "o1", "internal", "t1", None, "tm1", None),
            "req-service-account": ("team", "tm1", "o1", "internal", "t1", None, "tm1", None),
            "req-agent": ("agent", "a1", "o2", "external", "t1", None, None, "a1"),
        }
        for request_id, (kind, subject_id, org_id, org_kind, tenant_id, user_id, team_id, agent_id) in expected_identity.items():
            row = rows[request_id]
            self.assertEqual(row["subject_kind"], kind, request_id)
            self.assertEqual(row["subject_id"], subject_id, request_id)
            self.assertEqual(row["org_id"], org_id, request_id)
            self.assertEqual(row["org_kind"], org_kind, request_id)
            self.assertEqual(row["tenant_id"], tenant_id, request_id)
            self.assertEqual(row["user_id"], user_id, request_id)
            self.assertEqual(row["team_id"], team_id, request_id)
            self.assertEqual(row["agent_id"], agent_id, request_id)
        self.assertEqual(
            rows["req-team"]["subject_id"], rows["req-service-account"]["subject_id"],
            "团队与服务账号沿用同一主体字段值",
        )
        self.assertNotEqual(
            rows["req-team"]["key_type"], rows["req-service-account"]["key_type"],
            "团队与服务账号必须靠 key_type 区分",
        )
        self.assertNotEqual(
            rows["req-personal"]["key_type"], rows["req-team-member"]["key_type"],
        )

        # 项目组合与密钥项目可见；来源仍只取 key / request / null。
        self.assertEqual(
            (
                rows["req-proj-override"]["project_id"],
                rows["req-proj-override"]["project_source"],
                rows["req-proj-override"]["key_project_id"],
                rows["req-proj-override"]["application_id"],
                rows["req-proj-override"]["application_source"],
                rows["req-proj-override"]["tool_id"],
                rows["req-proj-override"]["tool_source"],
            ),
            ("p-req", "request", "p-key", "app-key", "key", "tool-key", "key"),
        )
        self.assertEqual(
            (
                rows["req-proj-nokey"]["project_id"],
                rows["req-proj-nokey"]["project_source"],
                rows["req-proj-nokey"]["key_project_id"],
            ),
            ("p-req", "request", None),
        )
        self.assertEqual(
            (
                rows["req-proj-none"]["project_id"],
                rows["req-proj-none"]["project_source"],
                rows["req-proj-none"]["key_project_id"],
            ),
            (None, None, None),
        )
        self.assertEqual(
            (
                rows["req-proj-keyonly"]["project_id"],
                rows["req-proj-keyonly"]["project_source"],
                rows["req-proj-keyonly"]["key_project_id"],
            ),
            ("p-key", "key", "p-key"),
        )

    async def test_by_request_returns_key_type_and_key_project(self):
        for request_id in (
            "req-personal",
            "req-team-member",
            "req-team",
            "req-service-account",
            "req-agent",
            "req-proj-override",
            "req-proj-nokey",
            "req-proj-none",
            "req-proj-keyonly",
        ):
            response = await self.client.get(f"/api/usage/events/by-request/{request_id}")
            self.assertEqual(response.status_code, 200, response.text)
            event = response.json()["event"]
            self.assertIsNotNone(event, request_id)
            self.assertEqual(list(event.keys()), EXPECTED_COLUMNS, request_id)
            for name in FORBIDDEN_FIELDS:
                self.assertNotIn(name, event)
        expected = {
            "req-personal": ("personal", "p-key-personal"),
            "req-team-member": ("team_member", "p-key-tm"),
            "req-team": ("team", "p-key-team"),
            "req-service-account": ("service_account", "p-key-sa"),
            "req-agent": ("agent", "p-key-agent"),
            "req-proj-override": ("personal", "p-key"),
            "req-proj-nokey": ("personal", None),
            "req-proj-none": ("personal", None),
            "req-proj-keyonly": ("personal", "p-key"),
        }
        for request_id, (key_type, key_project_id) in expected.items():
            response = await self.client.get(f"/api/usage/events/by-request/{request_id}")
            event = response.json()["event"]
            self.assertEqual(event["key_type"], key_type, request_id)
            self.assertEqual(event["key_project_id"], key_project_id, request_id)
        override = (
            await self.client.get("/api/usage/events/by-request/req-proj-override")
        ).json()["event"]
        self.assertEqual(override["project_id"], "p-req")
        self.assertEqual(override["project_source"], "request")
        self.assertEqual(override["key_project_id"], "p-key")

    async def test_legacy_db_without_new_columns_returns_null_for_key_fields(self):
        with mock.patch.object(main, "USAGE_DB", str(self.usage_legacy)):
            response = await self.client.get(
                "/api/usage/events", params={"from": W_FROM, "to": W_TO, "limit": 20}
            )
            self.assertEqual(response.status_code, 200, response.text)
            rows = response.json()["rows"]
            self.assertEqual([row["request_id"] for row in rows], ["req-old-2025"])
            row = rows[0]
            self.assertEqual(list(row.keys()), EXPECTED_COLUMNS, "缺列也保持固定列形状与顺序")
            self.assertIsNone(row["key_type"], "老库缺 key_type 必须按 null 返回，不猜类别")
            self.assertIsNone(row["key_project_id"], "老库缺 key_project_id 必须按 null 返回")
            self.assertEqual(row["project_id"], "p-old")
            self.assertEqual(row["project_source"], "key")
            self.assertEqual(row["subject_kind"], "person")
            self.assertEqual(row["subject_id"], "u1")
            self.assertEqual(row["user_id"], "u1")

            by_request = await self.client.get("/api/usage/events/by-request/req-old-2025")
            self.assertEqual(by_request.status_code, 200, by_request.text)
            event = by_request.json()["event"]
            self.assertEqual(list(event.keys()), EXPECTED_COLUMNS)
            self.assertIsNone(event["key_type"])
            self.assertIsNone(event["key_project_id"])
            self.assertEqual(event["project_id"], "p-old")
            self.assertEqual(event["project_source"], "key")

    async def test_chat_usage_events_tool_returns_key_fields_and_updated_description(self):
        result = chat_tools.tool_usage_events(
            {"from": W_FROM, "to": W_TO, "limit": 50}, ctx={"role": "platform_admin"}
        )
        self.assertTrue(result.get("ok"), result)
        rows = {row["request_id"]: row for row in result["events"]}
        self.assertEqual(set(rows), {row[0] for row in NEW_ROWS})
        for row in rows.values():
            self.assertEqual(set(row.keys()), set(main.EVENT_COLUMNS))
            self.assertIn(row["key_type"], (None, *KEY_TYPES))
            for name in FORBIDDEN_FIELDS:
                self.assertNotIn(name, row)
        self.assertEqual(rows["req-service-account"]["key_type"], "service_account")
        self.assertEqual(rows["req-team"]["key_type"], "team")
        self.assertEqual(rows["req-proj-override"]["project_id"], "p-req")
        self.assertEqual(rows["req-proj-override"]["project_source"], "request")
        self.assertEqual(rows["req-proj-override"]["key_project_id"], "p-key")
        self.assertIsNone(rows["req-proj-nokey"]["key_project_id"])

        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        usage_events = declarations["usage_events"]
        description = " ".join(
            str(usage_events.get(key, "")) for key in ("summary", "description")
        )
        self.assertIn("归属类别", description, "usage_events 工具说明应写明返回归属类别")
        self.assertIn("密钥项目", description, "usage_events 工具说明应写明返回密钥项目")
        self.assertIn("归属来源", description, "既有归属来源说明不丢")

    async def test_chat_usage_events_tool_legacy_db_returns_null_key_fields(self):
        with mock.patch.object(main, "USAGE_DB", str(self.usage_legacy)):
            result = chat_tools.tool_usage_events(
                {"from": W_FROM, "to": W_TO, "limit": 10}, ctx={"role": "platform_admin"}
            )
        self.assertTrue(result.get("ok"), result)
        rows = result["events"]
        self.assertEqual([row["request_id"] for row in rows], ["req-old-2025"])
        self.assertIsNone(rows[0]["key_type"])
        self.assertIsNone(rows[0]["key_project_id"])
        self.assertEqual(rows[0]["project_id"], "p-old")
        self.assertEqual(rows[0]["project_source"], "key")


class UsageEventIdentityA2uiTests(unittest.TestCase):
    def _events(self):
        return [
            {
                "request_id": request_id,
                "ts": ts,
                "org_id": org_id,
                "org_kind": org_kind,
                "subject_kind": subject_kind,
                "subject_id": subject_id,
                "virtual_key_id": virtual_key_id,
                "project_id": project_id,
                "project_source": project_source,
                "application_id": application_id,
                "application_source": application_source,
                "tool_id": tool_id,
                "tool_source": tool_source,
                "model": model,
                "status_code": 200,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "usage_state": "captured",
                "latency_ms": 900,
                "ttft_ms": 120,
                "key_type": key_type,
                "key_project_id": key_project_id,
            }
            for (
                request_id, ts, org_id, org_kind, subject_kind, subject_id, virtual_key_id,
                project_id, project_source, application_id, application_source, tool_id,
                tool_source, model, status_code, tokens_in, tokens_out, user_id, team_id,
                agent_id, key_type, key_project_id,
            ) in NEW_ROWS
        ] + [
            {
                "request_id": "req-old-legacy",
                "ts": "2026-12-10T00:00:30Z",
                "org_id": "o1",
                "org_kind": "internal",
                "subject_kind": "person",
                "subject_id": "sub-old",
                "virtual_key_id": "k-old",
                "project_id": "p-old",
                "project_source": "key",
                "application_id": None,
                "application_source": None,
                "tool_id": None,
                "tool_source": None,
                "model": "m1",
                "status_code": 200,
                "tokens_in": 10,
                "tokens_out": 5,
                "usage_state": "captured",
                "latency_ms": 900,
                "ttft_ms": 120,
                "key_type": None,
                "key_project_id": None,
            }
        ]

    def _table(self):
        events = self._events()
        result = {
            "ok": True,
            "events": events,
            "total": len(events),
            "failed": 0,
            "rejected": 0,
            "tokens_in": 100,
            "tokens_out": 50,
            "limit": 50,
            "offset": 0,
            "returned": len(events),
        }
        blocks, diag = chat_a2ui.blocks_for_tool("usage_events", result, "p")
        self.assertEqual(diag, [])
        table = next(block for block in blocks if block.get("component") == "Table")
        request_index = table["columns"].index("请求编号")
        return table, {row[request_index]: row for row in table["rows"]}

    def test_ac1_a2ui_shows_key_type_label_and_falls_back_when_null(self):
        table, rows = self._table()
        headers = table["columns"]
        self.assertIn("归属（来源）", headers, "既有归属（来源）列保留")
        for request_id, key_type in (
            ("req-personal", "personal"),
            ("req-team-member", "team_member"),
            ("req-team", "team"),
            ("req-service-account", "service_account"),
            ("req-agent", "agent"),
        ):
            row_text = " | ".join(rows[request_id])
            label = KEY_TYPE_TEXT[key_type]
            self.assertIn(label, row_text, f"{request_id} 应显示归属类别 {label}: {row_text}")
            self.assertNotIn("None", row_text)
            self.assertNotIn("null", row_text)
        team_text = " | ".join(rows["req-team"])
        self.assertNotIn("团队成员", team_text, "团队行不得显示成团队成员")
        self.assertNotIn("服务账号", team_text, "团队行不得显示成服务账号")
        sa_text = " | ".join(rows["req-service-account"])
        self.assertIn("服务账号", sa_text)
        self.assertNotIn("团队成员", sa_text)
        member_text = " | ".join(rows["req-team-member"])
        self.assertIn("团队成员", member_text)
        self.assertNotIn("服务账号", member_text)
        personal_text = " | ".join(rows["req-personal"])
        self.assertIn("个人", personal_text)
        self.assertNotIn("服务账号", personal_text)

        old_text = " | ".join(rows["req-old-legacy"])
        self.assertIn("person", old_text, "旧行 key_type 为空时回退 subject_kind")
        self.assertIn("sub-old", old_text, "旧行 key_type 为空时回退 subject_id")
        for label in KEY_TYPE_TEXT.values():
            self.assertNotIn(label, old_text, f"旧行不得猜成任何归属类别 {label}: {old_text}")

    def test_ac3_a2ui_shows_key_project_suffix_only_when_distinct(self):
        table, rows = self._table()
        headers = table["columns"]
        column = headers.index("归属（来源）")

        override = rows["req-proj-override"][column]
        self.assertIn("项目 p-req（请求）", override)
        self.assertIn("密钥项目 p-key", override, "请求项目与密钥项目不同时追加密钥项目")
        self.assertNotIn("None", override)
        self.assertNotIn("null", override)

        equal = rows["req-proj-keyonly"][column]
        self.assertIn("项目 p-key（密钥）", equal)
        self.assertNotIn("密钥项目", equal, "密钥项目等于有效项目时不重复追加")

        no_key = rows["req-proj-nokey"][column]
        self.assertIn("项目 p-req（请求）", no_key)
        self.assertNotIn("密钥项目", no_key, "密钥无绑定项目时不追加")

        none = rows["req-proj-none"][column]
        self.assertIn("项目 —", none)
        self.assertNotIn("密钥项目", none)

        old = rows["req-old-legacy"][column]
        self.assertIn("项目 p-old（密钥）", old, "既有归属来源展示保持不变")
        self.assertNotIn("密钥项目", old)

    def test_ac3_a2ui_has_no_forbidden_or_sensitive_fields(self):
        table, _rows = self._table()
        flat = str(table)
        for name in FORBIDDEN_FIELDS:
            self.assertNotIn(name, flat, f"A2UI 表不得出现 {name}")


class UsageEventIdentityHistoryGuardTests(unittest.TestCase):
    def test_history_guard_event_columns_keep_existing_prefix_and_no_request_project_id(self):
        self.assertEqual(
            main.EVENT_COLUMNS[: len(BASE_COLUMNS)],
            BASE_COLUMNS,
            "既有固定列顺序不得改动；本议题只在末尾追加",
        )
        for name in ("request_project_id", "key_application_id", "key_tool_id"):
            self.assertNotIn(name, main.EVENT_COLUMNS, f"固定列不得新增 {name}")
        self.assertEqual(
            perm.classify_route("GET", "/api/usage/events"),
            ("action", "usage.events.read"),
            "用量事件读取权限动作不变",
        )
        self.assertTrue(perm.evaluate("platform_admin", "usage.events.read").allowed)
        self.assertTrue(perm.evaluate("ops", "usage.events.read").allowed)
        self.assertTrue(perm.evaluate("internal_readonly", "usage.events.read").allowed)
        self.assertFalse(perm.evaluate("cost_admin", "usage.events.read").allowed)


if __name__ == "__main__":
    unittest.main()
