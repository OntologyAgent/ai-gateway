"""M10.9 绑定组织角色 GET /api/usage/summary?window_days=7 的数据范围与字段测试。"""

from __future__ import annotations

from datetime import timedelta

from tests.backend.portal_fixture import PortalTestBase, utc_today


class UsageSummaryScopeTests(PortalTestBase):
    async def test_bound_org_admin_window_7_days_scoped_and_rates(self):
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        response = await self.client.get("/api/usage/summary?window_days=7")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        today_date = utc_today()
        today = today_date.isoformat()
        self.assertEqual(body["window_days"], 7)
        self.assertEqual(body["from_day"], (today_date - timedelta(days=6)).isoformat())
        self.assertEqual(body["to_day"], today)
        # 只统计 org-a 近 7 天：今日 5 次 + 6 天前 1 次；7 天前（第 8 天）的 100 次与 org-b 的 7 次都不计入
        self.assertEqual(body["total"], 6)
        self.assertEqual(body["failed"], 1)
        self.assertEqual(body["rejected"], 0)
        self.assertEqual(body["tokens_in"], 60)
        self.assertEqual(body["tokens_out"], 25)
        self.assertEqual(body["by_status"], {"200": 5, "500": 1})
        self.assertEqual(body["by_endpoint"], [{"endpoint_id": "e-alpha-chat", "total": 6, "failed": 1}])
        # 可用率 = (6 - 1) / 6，错误率 = (5xx + 被拒) / 6
        self.assertEqual(body["availability_rate"], round(5 / 6, 4))
        self.assertEqual(body["error_rate"], round(1 / 6, 4))
        self.assertNotIn("org-b", response.text)
        self.assertNotIn("e-gamma", response.text)

        # 第 8 天边界：window_days=8 才把 7 天前的 100 次计入
        wider = await self.client.get("/api/usage/summary?window_days=8")
        self.assertEqual(wider.status_code, 200, wider.text)
        self.assertEqual(wider.json()["total"], 106)
        self.assertEqual(wider.json()["availability_rate"], round(105 / 106, 4))

        # window_hours=168 与 window_days=7 同口径
        hours = await self.client.get("/api/usage/summary?window_hours=168")
        self.assertEqual(hours.status_code, 200, hours.text)
        self.assertEqual(hours.json()["window_days"], 7)
        self.assertEqual(hours.json()["total"], 6)

    async def test_org_member_team_scope_narrows_projects(self):
        # org_member 加入团队 tm-a（项目 p-a）：只统计 p-a，其他项目不计
        self.add_membership(self.ext_id, "org-a", "org_member")
        import sqlite3

        conn = sqlite3.connect(self.keys)
        conn.execute("INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', ?, 'user', 1)", (self.ext_id,))
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.usage)
        today = utc_today().isoformat()
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                today, "org-a", "internal", "p-other", "", "k-a", "m-alpha", "p-a",
                "e-alpha-chat", 200, 9, 0, 0, 90, 9, 0, 0, today + "T10:00:00Z",
            ),
        )
        conn.commit(); conn.close()
        self.use_account(self.ext_id, "external")
        response = await self.client.get("/api/usage/summary?window_days=7")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["total"], 6)

    async def test_no_calls_yields_null_rates(self):
        self.add_membership(self.ext2_id, "org-c", "org_admin")
        self.use_account(self.ext2_id, "external")
        response = await self.client.get("/api/usage/summary?window_days=7")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["total"], 0)
        self.assertEqual(body["failed"], 0)
        self.assertEqual(body["rejected"], 0)
        self.assertIsNone(body["availability_rate"])
        self.assertIsNone(body["error_rate"])
        self.assertEqual(body["by_status"], {})
