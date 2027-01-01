"""议题 #206 滚动近 24 小时失败汇总 GET /api/usage/events/summary 单测（ASGI 真路由 + 临时库）。

覆盖 AC-1：汇总与失败列表同滚动窗口、跨统计时区零点仍含前一日窗口内记录、total/failed/rejected/by_status
恒等、数据范围、参数校验、失败关闭与权限路由登记；历史守卫：既有 /api/usage/events 契约不变。
设计：docs/design/206-熔断与失败页近24小时失败汇总.md。
"""

from __future__ import annotations

import re
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore

USAGE_SCHEMA = """
CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE usage_daily (
    day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL,
    project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
    model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL,
    status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
    rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
    PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
);
CREATE TABLE usage_events (
    request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT,
    subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT,
    tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER,
    tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
    usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER
);
CREATE TABLE rejected_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
    status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT, client_id TEXT, detail TEXT
);
"""

REGISTRY_SCHEMA = """
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

EVENT_INSERT = "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
DAILY_INSERT = "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
SUMMARY_KEYS = {"sampled_at", "hours", "total", "failed", "rejected", "by_status"}
SAMPLED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _offset_text(minutes: int) -> str:
    if minutes == 0:
        return "UTC"
    sign = "+" if minutes > 0 else "-"
    value = abs(minutes)
    return f"{sign}{value // 60:02d}:{value % 60:02d}"


def _offset_for_local_time(target_minutes: int, now: datetime) -> int:
    """返回让本地时间落在 target_minutes（当天分钟数）的统计时区偏移。"""
    offset = target_minutes - (now.hour * 60 + now.minute)
    while offset < -720:
        offset += 1440
    while offset > 840:
        offset -= 1440
    return offset


class UsageEventsSummaryTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(REGISTRY_SCHEMA)
        conn.execute("INSERT INTO settings(key, value) VALUES ('usage.day_offset', '+08:00')")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER);
            CREATE TABLE projects (id TEXT PRIMARY KEY, team_id TEXT, enabled INTEGER);
            CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER);
            CREATE TABLE teams (id TEXT PRIMARY KEY, organization_id TEXT, enabled INTEGER);
            """
        )
        conn.commit()
        conn.close()
        self._reset_usage_db()
        self.ctx = {
            "account_id": "acc-1", "login_name": "root", "display_name": "Root",
            "kind": "internal", "session_id": "sess-1", "must_change_password": False,
        }
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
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

    def _reset_usage_db(self, schema: str = USAGE_SCHEMA, day_offset_minutes: int = 480) -> None:
        if self.usage.exists():
            self.usage.unlink()
        conn = sqlite3.connect(self.usage)
        conn.executescript(schema)
        if "usage_meta" in schema:
            conn.execute("INSERT INTO usage_meta(key, value) VALUES ('day_offset_minutes', ?)", (str(day_offset_minutes),))
        conn.commit()
        conn.close()

    @staticmethod
    def _event_values(
        request_id: str, moment: datetime, status_code: int, *,
        org_id: str = "org-a", project_id: str = "p1", model: str = "deepseek-v4",
    ) -> tuple:
        return (
            request_id, _iso(moment), org_id, "internal", "user", "sub-a", "k1", project_id,
            "app1", "tool1", model, "e1", status_code, 100, 50, 10, "captured", 900, 120,
        )

    def _add_event(
        self, request_id: str, moment: datetime, status_code: int, *,
        org_id: str = "org-a", project_id: str = "p1", model: str = "deepseek-v4",
    ) -> None:
        conn = sqlite3.connect(self.usage)
        conn.execute(
            EVENT_INSERT,
            self._event_values(request_id, moment, status_code, org_id=org_id, project_id=project_id, model=model),
        )
        conn.commit()
        conn.close()

    def _add_daily(self, day: str, status_code: int, *, calls: int, failed: int, rejected: int) -> None:
        conn = sqlite3.connect(self.usage)
        conn.execute(
            DAILY_INSERT,
            (
                day, "org-a", "internal", "p1", "app1", "k1", "deepseek-v4", "deepseek", "e1",
                status_code, calls, failed, rejected, 10, 5, 0, 0, f"{day}T08:00:00Z",
            ),
        )
        conn.commit()
        conn.close()

    def _set_day_offset(self, minutes: int) -> None:
        conn = sqlite3.connect(self.registry)
        conn.execute("UPDATE settings SET value = ? WHERE key = 'usage.day_offset'", (_offset_text(minutes),))
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.execute("UPDATE usage_meta SET value = ? WHERE key = 'day_offset_minutes'", (str(minutes),))
        conn.commit()
        conn.close()


class UsageEventsSummaryTests(UsageEventsSummaryTestBase):
    async def test_events_summary_matches_rolling_events_window_and_identities(self):
        # 近 1 小时内 3 条；1–24 小时之间 3 条；24 小时之外 1 条不计入
        self._add_event("ev-200", self.now - timedelta(minutes=5), 200)
        self._add_event("ev-500", self.now - timedelta(minutes=10), 500)
        self._add_event("ev-401", self.now - timedelta(minutes=15), 401)
        self._add_event("ev-502", self.now - timedelta(hours=2), 502)
        self._add_event("ev-429", self.now - timedelta(hours=6), 429)
        self._add_event("ev-404", self.now - timedelta(hours=7), 404)
        self._add_event("ev-old-500", self.now - timedelta(hours=25), 500)

        response = await self.client.get("/api/usage/events/summary?hours=24")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body), SUMMARY_KEYS)
        self.assertRegex(body["sampled_at"], SAMPLED_AT_RE)
        self.assertEqual(body["hours"], 24)
        self.assertEqual(body["total"], 6)
        self.assertEqual(body["failed"], 2)
        # 新接口 rejected 与日汇总同定义：只算 401/429，不含 404
        self.assertEqual(body["rejected"], 2)
        self.assertEqual(
            body["by_status"],
            {"200": 1, "500": 1, "502": 1, "401": 1, "429": 1, "404": 1},
        )
        self.assertEqual(body["total"], sum(body["by_status"].values()))
        self.assertEqual(
            body["failed"],
            sum(count for code, count in body["by_status"].items() if int(code) >= 500),
        )
        self.assertEqual(
            body["rejected"],
            body["by_status"].get("401", 0) + body["by_status"].get("429", 0),
        )

        # 与失败列表同一时间窗：/api/usage/events?hours=24 及 status=5xx 逐项一致
        all_events = await self.client.get("/api/usage/events?hours=24&limit=500")
        self.assertEqual(all_events.status_code, 200, all_events.text)
        all_body = all_events.json()
        self.assertEqual(all_body["total"], body["total"])
        self.assertEqual(all_body["failed"], body["failed"])
        self.assertNotIn("ev-old-500", {row["request_id"] for row in all_body["rows"]})

        failed_events = await self.client.get("/api/usage/events?hours=24&status=5xx&limit=500")
        self.assertEqual(failed_events.status_code, 200, failed_events.text)
        failed_body = failed_events.json()
        self.assertEqual(failed_body["total"], body["failed"])
        self.assertEqual({row["request_id"] for row in failed_body["rows"]}, {"ev-500", "ev-502"})
        self.assertEqual(
            failed_body["total"],
            sum(count for code, count in body["by_status"].items() if int(code) >= 500),
        )

        # 默认 hours=24 与显式 24 一致；小时参数缩小窗口
        default_body = (await self.client.get("/api/usage/events/summary")).json()
        self.assertEqual(default_body["hours"], 24)
        self.assertEqual(default_body["total"], 6)
        one_hour = await self.client.get("/api/usage/events/summary?hours=1")
        self.assertEqual(one_hour.status_code, 200, one_hour.text)
        one_body = one_hour.json()
        self.assertEqual(one_body["hours"], 1)
        self.assertEqual(one_body["total"], 3)
        self.assertEqual(one_body["failed"], 1)
        self.assertEqual(one_body["rejected"], 1)
        self.assertEqual(one_body["by_status"], {"200": 1, "500": 1, "401": 1})

    async def test_events_summary_crosses_stats_timezone_midnight(self):
        # 让统计时区本地时间约为 02:00：零点前最后 24 小时内跨了两个本地自然日
        offset = _offset_for_local_time(120, self.now)
        self._set_day_offset(offset)
        local_day = (self.now + timedelta(minutes=offset)).date()
        yesterday = local_day - timedelta(days=1)

        # 今日本地：0.5 小时前；前一日本地：6 小时前（仍在滚动 24 小时内）；更早：25 小时前（窗外）
        self._add_event("today-200", self.now - timedelta(minutes=30), 200)
        self._add_event("today-500", self.now - timedelta(minutes=40), 500)
        self._add_event("prev-401", self.now - timedelta(hours=6), 401)
        self._add_event("prev-429", self.now - timedelta(hours=6), 429)
        self._add_event("prev-500", self.now - timedelta(hours=6), 500)
        self._add_event("older-500", self.now - timedelta(hours=25), 500)

        # 日汇总按本地自然日：今日只有刚过的两条，前一日有 4 条（含 25 小时前那条）
        self._add_daily(local_day.isoformat(), 200, calls=1, failed=0, rejected=0)
        self._add_daily(local_day.isoformat(), 500, calls=1, failed=1, rejected=0)
        self._add_daily(yesterday.isoformat(), 401, calls=1, failed=0, rejected=1)
        self._add_daily(yesterday.isoformat(), 429, calls=1, failed=0, rejected=1)
        self._add_daily(yesterday.isoformat(), 500, calls=2, failed=2, rejected=0)

        day_summary = await self.client.get("/api/usage/summary?window_days=1")
        self.assertEqual(day_summary.status_code, 200, day_summary.text)
        day_body = day_summary.json()
        self.assertEqual(day_body["total"], 2, "日汇总当日口径只含本地今日")
        self.assertEqual(day_body["failed"], 1)
        self.assertEqual(day_body["rejected"], 0)

        rolling = await self.client.get("/api/usage/events/summary?hours=24")
        self.assertEqual(rolling.status_code, 200, rolling.text)
        body = rolling.json()
        self.assertEqual(body["total"], 5, "滚动 24 小时必须仍含零点前最后 24 小时内的请求")
        self.assertEqual(body["failed"], 2)
        self.assertEqual(body["rejected"], 2)
        self.assertEqual(body["by_status"], {"200": 1, "500": 2, "401": 1, "429": 1})

        events = await self.client.get("/api/usage/events?hours=24&limit=500")
        self.assertEqual(events.status_code, 200, events.text)
        events_body = events.json()
        self.assertEqual(events_body["total"], body["total"])
        self.assertEqual(events_body["failed"], body["failed"])
        request_ids = {row["request_id"] for row in events_body["rows"]}
        self.assertEqual(request_ids, {"today-200", "today-500", "prev-401", "prev-429", "prev-500"})

    async def test_events_summary_hours_validation_and_read_only(self):
        self._add_event("old-200", self.now - timedelta(days=40), 200)
        empty = await self.client.get("/api/usage/events/summary?hours=1")
        self.assertEqual(empty.status_code, 200, empty.text)
        empty_body = empty.json()
        self.assertEqual(empty_body["hours"], 1)
        self.assertEqual(empty_body["total"], 0)
        self.assertEqual(empty_body["failed"], 0)
        self.assertEqual(empty_body["rejected"], 0)
        self.assertEqual(empty_body["by_status"], {})

        for query in ("hours=0", "hours=-1", "hours=8785", "hours=abc"):
            invalid = await self.client.get("/api/usage/events/summary?" + query)
            self.assertEqual(invalid.status_code, 422, f"{query}: {invalid.text}")

        max_window = await self.client.get("/api/usage/events/summary?hours=8784")
        self.assertEqual(max_window.status_code, 200, max_window.text)
        self.assertEqual(max_window.json()["total"], 1)

        post = await self.client.post("/api/usage/events/summary?hours=24")
        self.assertEqual(post.status_code, 405, "汇总接口必须只读，不提供写方法")

    async def test_events_summary_requires_session(self):
        with mock.patch.object(main, "_session", return_value=None):
            response = await self.client.get("/api/usage/events/summary?hours=24")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "unauthenticated")

    async def test_events_summary_fails_closed_and_reads_only_event_table(self):
        self._add_event("ev-500", self.now - timedelta(minutes=10), 500)
        with mock.patch.object(main, "USAGE_DB", ""):
            missing = await self.client.get("/api/usage/events/summary?hours=24")
        self.assertEqual(missing.status_code, 503)
        self.assertEqual(missing.json()["error"], "usage_db_not_configured")

        broken = Path(self.tmp.name) / "broken.db"
        sqlite3.connect(broken).close()
        with mock.patch.object(main, "USAGE_DB", str(broken)):
            unreadable = await self.client.get("/api/usage/events/summary?hours=24")
        self.assertEqual(unreadable.status_code, 503)
        self.assertEqual(unreadable.json()["error"], "usage_db_unreadable")

        # 只有明细表、没有 usage_daily / usage_meta 的库也能算：只读 usage_events
        events_only = Path(self.tmp.name) / "events-only.db"
        conn = sqlite3.connect(events_only)
        conn.executescript(
            """
            CREATE TABLE usage_events (
                request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT,
                subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT,
                tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER
            );
            """
        )
        conn.execute(EVENT_INSERT, self._event_values("ev-only", self.now - timedelta(minutes=5), 200))
        conn.commit()
        conn.close()
        with mock.patch.object(main, "USAGE_DB", str(events_only)):
            works = await self.client.get("/api/usage/events/summary?hours=24")
        self.assertEqual(works.status_code, 200, works.text)
        self.assertEqual(works.json()["total"], 1)
        self.assertEqual(works.json()["by_status"], {"200": 1})

    async def test_events_summary_respects_data_scope(self):
        self._add_event("a-p1-200", self.now - timedelta(minutes=5), 200, org_id="org-a", project_id="p1")
        self._add_event("a-p1-500", self.now - timedelta(minutes=6), 500, org_id="org-a", project_id="p1")
        self._add_event("a-p2-500", self.now - timedelta(minutes=7), 500, org_id="org-a", project_id="p2")
        self._add_event("b-p1-200", self.now - timedelta(minutes=8), 200, org_id="org-b", project_id="p1")

        org_scope = {"unrestricted": False, "org_ids": ["org-a"], "projects": None, "role": "org_admin", "admin_org_ids": ["org-a"]}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=org_scope):
            scoped = await self.client.get("/api/usage/events/summary?hours=24")
            self.assertEqual(scoped.status_code, 200, scoped.text)
            body = scoped.json()
            self.assertEqual(body["total"], 3)
            self.assertEqual(body["failed"], 2)
            self.assertEqual(body["rejected"], 0)
            self.assertEqual(body["by_status"], {"200": 1, "500": 2})
            listing = await self.client.get("/api/usage/events?hours=24&limit=500")
            self.assertEqual(listing.json()["total"], body["total"])

        project_scope = {"unrestricted": False, "org_ids": ["org-a"], "projects": ["p1"], "role": "org_member", "admin_org_ids": ["org-a"]}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=project_scope):
            narrowed = await self.client.get("/api/usage/events/summary?hours=24")
            self.assertEqual(narrowed.status_code, 200, narrowed.text)
            self.assertEqual(narrowed.json()["total"], 2)
            self.assertEqual(narrowed.json()["by_status"], {"200": 1, "500": 1})

        invalid_scope = {"unrestricted": False, "invalid": True, "org_ids": []}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=invalid_scope):
            none = await self.client.get("/api/usage/events/summary?hours=24")
            self.assertEqual(none.status_code, 200, none.text)
            self.assertEqual(none.json()["total"], 0)
            self.assertEqual(none.json()["by_status"], {})

    async def test_usage_events_legacy_contract_unchanged(self):
        """历史守卫：既有事件接口与既有字段语义不变（rejected 仍为 4xx，不新增 by_status）。"""
        self._add_event("ev-200", self.now - timedelta(minutes=5), 200)
        self._add_event("ev-500", self.now - timedelta(minutes=6), 500)
        self._add_event("ev-401", self.now - timedelta(minutes=7), 401)
        self._add_event("ev-429", self.now - timedelta(minutes=8), 429)
        self._add_event("ev-404", self.now - timedelta(minutes=9), 404)

        response = await self.client.get("/api/usage/events?hours=24&limit=10")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        for key in ("sampled_at", "total", "failed", "rejected", "tokens_in", "tokens_out", "limit", "offset", "rows"):
            self.assertIn(key, body)
        self.assertNotIn("by_status", body, "既有事件接口不新增 by_status 字段")
        self.assertEqual(body["total"], 5)
        self.assertEqual(body["failed"], 1)
        self.assertEqual(body["rejected"], 3, "既有 rejected 仍按 4xx 统计（含 404）")
        self.assertEqual(set(body["rows"][0]), set(main.EVENT_COLUMNS))
        row = body["rows"][0]
        for source_column in ("project_source", "application_source", "tool_source"):
            self.assertIn(source_column, row, "老用量库缺来源列也要保留固定列形状")
            self.assertIsNone(row[source_column], "老库缺来源列必须按 null 返回，不得伪造来源")

        invalid = await self.client.get("/api/usage/events?status=weird")
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error"], "invalid_status")


class UsageEventsSummaryPermissionTests(unittest.TestCase):
    def test_events_summary_route_classified_usage_events_read(self):
        self.assertEqual(
            perm.classify_route("GET", "/api/usage/events/summary"),
            ("action", "usage.events.read"),
        )
        self.assertIsNone(perm.classify_route("POST", "/api/usage/events/summary"))

    def test_usage_events_read_action_matrix_unchanged(self):
        """历史守卫：不新增动作，usage.events.read 的角色规则保持不变。"""
        self.assertEqual(len(perm.ACTIONS), 35)
        self.assertTrue(perm.evaluate("platform_admin", "usage.events.read").allowed)
        self.assertTrue(perm.evaluate("ops", "usage.events.read").allowed)
        self.assertTrue(perm.evaluate("internal_readonly", "usage.events.read").allowed)
        self.assertFalse(perm.evaluate("cost_admin", "usage.events.read").allowed)
        self.assertFalse(perm.evaluate("internal_member", "usage.events.read").allowed)


if __name__ == "__main__":
    unittest.main()
