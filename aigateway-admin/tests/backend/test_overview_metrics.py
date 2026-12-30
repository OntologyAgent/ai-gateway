"""#208 首页概览近 24 小时窗口汇总接口与既有口径守卫测试。

设计：docs/design/208-首页概览近24小时用量与待处理熔断.md。
新增接口 GET /api/usage/summary/window 的契约与边界，以及既有 /api/usage/summary、
/api/usage/events 口径不变的守卫。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from unittest import mock

from server import main
from server.auth import permissions as perm
from tests.backend.portal_fixture import PortalTestBase

USAGE_EVENTS_DDL = """
CREATE TABLE usage_events (
    request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT,
    subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT,
    tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER,
    tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
    usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER
)
"""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _offset_label(minutes: int) -> str:
    if minutes == 0:
        return "UTC"
    sign = "+" if minutes > 0 else "-"
    hours, mins = divmod(abs(minutes), 60)
    return f"{sign}{hours:02d}:{mins:02d}"


class OverviewUsageWindowTests(PortalTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._events_table_ready = False

    def _ensure_events_table(self) -> None:
        if self._events_table_ready:
            return
        conn = sqlite3.connect(self.usage)
        conn.execute(USAGE_EVENTS_DDL)
        conn.commit()
        conn.close()
        self._events_table_ready = True

    def _insert_events(self, rows: list[tuple[str, str, str, str, int]]) -> None:
        """rows: (request_id, ts, org_id, project_id, status_code)"""
        self._ensure_events_table()
        conn = sqlite3.connect(self.usage)
        conn.executemany(
            "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    request_id, ts, org_id, "internal", "user", "sub-a", "k-a",
                    project_id, "app1", "tool1", "m-alpha", "e-alpha-chat",
                    status_code, 10, 5, 0, "captured", 100, 50,
                )
                for request_id, ts, org_id, project_id, status_code in rows
            ],
        )
        conn.commit()
        conn.close()

    def _set_stats_offset(self, minutes: int) -> None:
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES ('usage.day_offset', ?)",
            (_offset_label(minutes),),
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.execute(
            "UPDATE usage_meta SET value = ? WHERE key = 'day_offset_minutes'",
            (str(minutes),),
        )
        conn.commit()
        conn.close()

    async def test_window_summary_rolling_24h_across_stats_timezone_midnight(self):
        """跨统计时区零点仍统计零点前最后 24 小时；failed/rejected/by_status 与总数恒等。"""
        now = datetime.now(timezone.utc)
        utc_minutes = now.hour * 60 + now.minute
        # 选一个合法统计时区偏移（-720..840 分钟），让当地时刻落在大约 00:05；
        # UTC 12:06–14:05 时 5-utc_minutes 会低于 -12:00 下限，按合法范围回绕吸收。
        if utc_minutes <= 14 * 60 + 5:
            offset = 5 - utc_minutes
        else:
            offset = 24 * 60 + 5 - utc_minutes
        if offset < -720:
            offset += 24 * 60
        if offset > 840:
            offset -= 24 * 60
        self.assertGreaterEqual(offset, -720)
        self.assertLessEqual(offset, 840)
        self._set_stats_offset(offset)
        local_now = now + timedelta(minutes=offset)
        local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        midnight_utc = local_midnight - timedelta(minutes=offset)
        assert midnight_utc <= now

        self._insert_events(
            [
                # 统计时区前一天 23:59 与 23:00：在滚动 24 小时内、按今日自然日会被排除
                ("req-pre-1", _iso(midnight_utc - timedelta(minutes=1)), "org-a", "p-a", 200),
                ("req-pre-2", _iso(midnight_utc - timedelta(minutes=1)), "org-a", "p-a", 500),
                ("req-pre-3", _iso(midnight_utc - timedelta(hours=1)), "org-a", "p-a", 401),
                # 统计时区当天零点后
                ("req-post-1", _iso(midnight_utc + timedelta(minutes=2)), "org-a", "p-a", 200),
                ("req-post-2", _iso(midnight_utc + timedelta(minutes=2)), "org-a", "p-a", 429),
                ("req-post-3", _iso(midnight_utc + timedelta(minutes=3)), "org-a", "p-a", 400),
                ("req-post-4", _iso(midnight_utc + timedelta(minutes=3)), "org-a", "p-a", 403),
                # 窗外：前一天零点与 30 小时前
                ("req-old-1", _iso(midnight_utc - timedelta(hours=24)), "org-a", "p-a", 500),
                ("req-old-2", _iso(midnight_utc - timedelta(hours=30)), "org-a", "p-a", 401),
            ]
        )
        response = await self.client.get("/api/usage/summary/window")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["hours"], 24)
        self.assertIn("sampled_at", body)
        expected_status = {"200": 2, "400": 1, "401": 1, "403": 1, "429": 1, "500": 1}
        self.assertEqual(body["by_status"], expected_status)
        self.assertEqual(body["total"], 7)
        self.assertEqual(body["failed"], 1)
        self.assertEqual(body["rejected"], 2)
        # 三项计数由同一结果集推导，恒等
        self.assertEqual(body["total"], sum(body["by_status"].values()))
        self.assertEqual(
            body["failed"],
            sum(n for code, n in body["by_status"].items() if int(code) >= 500),
        )
        self.assertEqual(
            body["rejected"],
            sum(n for code, n in body["by_status"].items() if code in ("401", "429")),
        )
        # 零点前的 200 与 500 计入，窗外的 500 与 401 不计入
        self.assertEqual(body["by_status"]["200"], 2)
        self.assertEqual(body["by_status"]["500"], 1)
        self.assertEqual(body["by_status"]["401"], 1)
        # 400/403 既不算 failed 也不算 rejected
        self.assertEqual(body["by_status"]["400"], 1)
        self.assertEqual(body["by_status"]["403"], 1)
        # 说明读的是 usage_events 明细而非日汇总：日汇总今日是 12 次，与窗口值无关
        daily = await self.client.get("/api/usage/summary?window_days=1")
        self.assertEqual(daily.status_code, 200, daily.text)
        self.assertNotEqual(daily.json()["total"], body["total"])

    async def test_window_summary_hours_window_and_invalid_parameters(self):
        """默认 hours=24，可传更短/更长窗口；非法参数返回 422。"""
        now = datetime.now(timezone.utc)
        self._insert_events(
            [
                ("req-30m", _iso(now - timedelta(minutes=30)), "org-a", "p-a", 200),
                ("req-90m", _iso(now - timedelta(minutes=90)), "org-a", "p-a", 500),
                ("req-3h", _iso(now - timedelta(hours=3)), "org-a", "p-a", 429),
                ("req-25h", _iso(now - timedelta(hours=25)), "org-a", "p-a", 401),
            ]
        )

        default = await self.client.get("/api/usage/summary/window")
        self.assertEqual(default.status_code, 200, default.text)
        default_body = default.json()
        self.assertEqual(default_body["hours"], 24)
        self.assertEqual(default_body["total"], 3)
        self.assertEqual(default_body["failed"], 1)
        self.assertEqual(default_body["rejected"], 1)
        self.assertEqual(default_body["by_status"], {"200": 1, "429": 1, "500": 1})

        one_hour = await self.client.get("/api/usage/summary/window?hours=1")
        self.assertEqual(one_hour.status_code, 200, one_hour.text)
        one_body = one_hour.json()
        self.assertEqual(one_body["hours"], 1)
        self.assertEqual(one_body["total"], 1)
        self.assertEqual(one_body["failed"], 0)
        self.assertEqual(one_body["rejected"], 0)
        self.assertEqual(one_body["by_status"], {"200": 1})

        two_hours = await self.client.get("/api/usage/summary/window?hours=2")
        self.assertEqual(two_hours.status_code, 200, two_hours.text)
        self.assertEqual(two_hours.json()["total"], 2)
        self.assertEqual(two_hours.json()["by_status"], {"200": 1, "500": 1})

        three_days = await self.client.get("/api/usage/summary/window?hours=72")
        self.assertEqual(three_days.status_code, 200, three_days.text)
        three_body = three_days.json()
        self.assertEqual(three_body["hours"], 72)
        self.assertEqual(three_body["total"], 4)
        self.assertEqual(three_body["failed"], 1)
        self.assertEqual(three_body["rejected"], 2)
        self.assertEqual(three_body["by_status"], {"200": 1, "401": 1, "429": 1, "500": 1})

        max_window = await self.client.get("/api/usage/summary/window?hours=8784")
        self.assertEqual(max_window.status_code, 200, max_window.text)

        for bad_hours in ("0", "-1", "8785", "abc"):
            bad = await self.client.get(f"/api/usage/summary/window?hours={bad_hours}")
            self.assertEqual(bad.status_code, 422, f"hours={bad_hours}: {bad.text}")

    async def test_window_summary_respects_bound_scope_and_cost_admin_permission(self):
        """数据范围与用量明细一致；路由归 usage.summary.read，成本管理员仍可读，不改 events 权限。"""
        now = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        self._insert_events(
            [
                ("req-a-pa", now, "org-a", "p-a", 200),
                ("req-a-pother", now, "org-a", "p-other", 500),
                ("req-b-pb", now, "org-b", "p-b", 401),
            ]
        )
        # 路由登记动作
        self.assertEqual(
            perm.classify_route("GET", "/api/usage/summary/window"),
            ("action", "usage.summary.read"),
        )

        # 平台超管：全量，且不接 status 过滤（传 status 也返回全量总数与分布）
        full = await self.client.get("/api/usage/summary/window?status=5xx")
        self.assertEqual(full.status_code, 200, full.text)
        full_body = full.json()
        self.assertEqual(full_body["total"], 3)
        self.assertEqual(full_body["failed"], 1)
        self.assertEqual(full_body["rejected"], 1)
        self.assertEqual(full_body["by_status"], {"200": 1, "401": 1, "500": 1})

        # 绑定组织管理员：只看 org-a，看不到 org-b
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        org_admin = await self.client.get("/api/usage/summary/window")
        self.assertEqual(org_admin.status_code, 200, org_admin.text)
        org_body = org_admin.json()
        self.assertEqual(org_body["total"], 2)
        self.assertEqual(org_body["failed"], 1)
        self.assertEqual(org_body["by_status"], {"200": 1, "500": 1})
        self.assertNotIn("org-b", org_admin.text)

        # 组织成员按团队项目收窄：只看 p-a
        self.add_membership(self.ext2_id, "org-a", "org_member")
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', ?, 'user', 1)",
            (self.ext2_id,),
        )
        conn.commit()
        conn.close()
        self.use_account(self.ext2_id, "external")
        member = await self.client.get("/api/usage/summary/window")
        self.assertEqual(member.status_code, 200, member.text)
        member_body = member.json()
        self.assertEqual(member_body["total"], 1)
        self.assertEqual(member_body["by_status"], {"200": 1})

        # 无效绑定范围：返回空结果，不泄漏数据
        invalid_scope = {"unrestricted": False, "invalid": True, "org_ids": []}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=invalid_scope):
            empty = await self.client.get("/api/usage/summary/window")
            self.assertEqual(empty.status_code, 200, empty.text)
            empty_body = empty.json()
            self.assertEqual(empty_body["total"], 0)
            self.assertEqual(empty_body["failed"], 0)
            self.assertEqual(empty_body["rejected"], 0)
            self.assertEqual(empty_body["by_status"], {})

        # 成本管理员没有 usage.events.read，但有 usage.summary.read：概览窗口接口可读
        cost_id = self.create_internal_account("cost", "cost_admin")
        self.use_account(cost_id, "internal")
        cost_window = await self.client.get("/api/usage/summary/window")
        self.assertEqual(cost_window.status_code, 200, cost_window.text)
        self.assertEqual(cost_window.json()["total"], 3)
        cost_summary = await self.client.get("/api/usage/summary?window_days=1")
        self.assertEqual(cost_summary.status_code, 200, cost_summary.text)
        cost_events = await self.client.get("/api/usage/events")
        self.assertEqual(cost_events.status_code, 403, cost_events.text)
        self.assertEqual(cost_events.json()["action"], "usage.events.read")

    async def test_window_summary_fails_closed_when_usage_db_missing_or_unreadable(self):
        """未接用量库 503 usage_db_not_configured；读库失败 503 usage_db_unreadable。"""
        with mock.patch.object(main, "USAGE_DB", ""):
            missing = await self.client.get("/api/usage/summary/window")
            self.assertEqual(missing.status_code, 503)
            self.assertEqual(missing.json()["error"], "usage_db_not_configured")

        missing_path = str(self.usage.parent / "missing-usage.db")
        with mock.patch.object(main, "USAGE_DB", missing_path):
            absent = await self.client.get("/api/usage/summary/window")
            self.assertEqual(absent.status_code, 503)
            self.assertEqual(absent.json()["error"], "usage_db_not_configured")

        broken = self.usage.parent / "broken-usage.db"
        sqlite3.connect(broken).close()
        with mock.patch.object(main, "USAGE_DB", str(broken)):
            unreadable = await self.client.get("/api/usage/summary/window")
            self.assertEqual(unreadable.status_code, 503, unreadable.text)
            self.assertEqual(unreadable.json()["error"], "usage_db_unreadable")

    async def test_existing_daily_summary_and_events_contracts_unchanged(self):
        """历史守卫：既有日汇总口径与用量事件接口的 rejected（4xx）口径保持不变（当前即通过）。"""
        now = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        self._insert_events(
            [
                ("req-200", now, "org-a", "p-a", 200),
                ("req-400", now, "org-a", "p-a", 400),
                ("req-401", now, "org-a", "p-a", 401),
                ("req-403", now, "org-a", "p-a", 403),
                ("req-429", now, "org-a", "p-a", 429),
                ("req-500", now, "org-a", "p-a", 500),
            ]
        )
        daily = await self.client.get("/api/usage/summary?window_days=1")
        self.assertEqual(daily.status_code, 200, daily.text)
        daily_body = daily.json()
        self.assertEqual(daily_body["total"], 12)
        self.assertEqual(daily_body["failed"], 7)
        self.assertEqual(daily_body["rejected"], 0)
        self.assertEqual(daily_body["by_status"], {"200": 5, "500": 7})
        self.assertEqual(daily_body["availability_rate"], round(5 / 12, 4))
        self.assertEqual(daily_body["error_rate"], round(7 / 12, 4))

        events = await self.client.get("/api/usage/events?limit=10")
        self.assertEqual(events.status_code, 200, events.text)
        events_body = events.json()
        self.assertEqual(events_body["total"], 6)
        self.assertEqual(events_body["failed"], 1)
        # 事件接口的 rejected 是全部 4xx（400/401/403/429），与窗口接口的 401/429 口径不同
        self.assertEqual(events_body["rejected"], 4)
