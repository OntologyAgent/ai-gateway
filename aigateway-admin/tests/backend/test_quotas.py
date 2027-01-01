"""M10.4 配额预计耗尽时间、组织范围裁剪与降级契约测试。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import server.main as main
from server.system import catalog_governance as governance
from tests.backend.portal_fixture import PortalTestBase


class ExpectedExhaustionTests(PortalTestBase):
    async def test_unlimited_zero_usage_and_total_period_return_none(self):
        now = datetime(2026, 12, 15, 6, 0, 0, tzinfo=timezone.utc)
        for policy in (
            {"max_requests": None},
            {"max_requests": -1},
            {"max_requests": 0},
            {},
        ):
            self.assertEqual(
                governance.expected_exhaustion(policy, {"requests": 100}, now=now, period="day"),
                (None, None),
                policy,
            )
        # 有上限但零用量 / 无用量数据：不估算
        self.assertEqual(
            governance.expected_exhaustion({"max_requests": 100}, {"requests": 0}, now=now, period="day"),
            (None, None),
        )
        self.assertEqual(
            governance.expected_exhaustion({"max_requests": 100}, {}, now=now, period="day"),
            (None, None),
        )
        # period=total 没有周期起点，不估算
        self.assertEqual(
            governance.expected_exhaustion({"max_requests": 100}, {"requests": 50}, now=now, period="total"),
            (None, None),
        )
        # 周期刚好开始（已过时间 0）不估算，避免除零
        midnight = datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            governance.expected_exhaustion({"max_requests": 100}, {"requests": 50}, now=midnight, period="day"),
            (None, None),
        )

    async def test_month_day_rates_boundaries_and_offsets(self):
        now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        # 月度周期：12-01 00:00 到 12-15 12:00 过了 14.5 天；已用 50、上限 100 -> 再过 14.5 天耗尽
        at, dimension = governance.expected_exhaustion(
            {"max_requests": 100}, {"requests": 50}, now=now, period="month"
        )
        self.assertEqual(at, "2026-12-30T00:00:00Z")
        self.assertEqual(dimension, "requests")

        # 日周期：06:00 已过 6h，已用 500/1000 -> 再过 6h 到 12:00 耗尽
        morning = datetime(2026, 12, 15, 6, 0, 0, tzinfo=timezone.utc)
        at, dimension = governance.expected_exhaustion(
            {"max_tokens": 1000}, {"tokens": 500}, now=morning, period="day"
        )
        self.assertEqual(at, "2026-12-15T12:00:00Z")
        self.assertEqual(dimension, "tokens")
        # 按当前速率在本周期结束（次日 00:00）前不会耗尽 -> null（不外推到下个周期）
        self.assertEqual(
            governance.expected_exhaustion(
                {"max_tokens": 1000}, {"tokens": 250}, now=morning, period="day"
            ),
            (None, None),
        )
        # 恰好落在周期终点也算本周期不会耗尽（>= 周期结束）
        self.assertEqual(
            governance.expected_exhaustion(
                {"max_tokens": 1000}, {"tokens": 500}, now=datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc), period="day"
            ),
            (None, None),
        )

        # 已用达到/超过上限：视为已耗尽，返回当前时刻
        exhausted_at, dimension = governance.expected_exhaustion(
            {"max_requests": 10}, {"requests": 10}, now=morning, period="day"
        )
        self.assertEqual(exhausted_at, "2026-12-15T06:00:00Z")
        self.assertEqual(dimension, "requests")
        over_at, over_dim = governance.expected_exhaustion(
            {"max_requests": 5}, {"requests": 9}, now=morning, period="day"
        )
        self.assertEqual(over_at, "2026-12-15T06:00:00Z")
        self.assertEqual(over_dim, "requests")

        # 金额维度同样可估（max_amount_micros / spent_micros）
        at, dimension = governance.expected_exhaustion(
            {"max_amount_micros": 1000}, {"spent_micros": 500}, now=morning, period="day"
        )
        self.assertEqual(at, "2026-12-15T12:00:00Z")
        self.assertEqual(dimension, "spent_micros")

        # 多个有上限维度取最早耗尽
        at, dimension = governance.expected_exhaustion(
            {"max_requests": 10, "max_tokens": 1000},
            {"requests": 5, "tokens": 750},
            now=morning,
            period="day",
        )
        # 请求：剩 5 / 已用 5 -> 再过 6h（12:00）；令牌：剩 250 / 已用 750 -> 再过 2h（08:00）取令牌
        self.assertEqual(at, "2026-12-15T08:00:00Z")
        self.assertEqual(dimension, "tokens")

        # 统计时区 +08:00：UTC 12-15 20:00 = 本地 12-16 04:00；本地当天起点 = UTC 12-15 16:00，已过 4h
        offset_now = datetime(2026, 12, 15, 20, 0, 0, tzinfo=timezone.utc)
        at, dimension = governance.expected_exhaustion(
            {"max_requests": 10},
            {"requests": 2},
            now=offset_now,
            offset_minutes=480,
            period="day",
        )
        # 剩 8 / 已用 2 -> 再过 16h -> UTC 12-16 12:00（早于本地次日 00:00 = UTC 16:00）
        self.assertEqual(at, "2026-12-16T12:00:00Z")
        self.assertEqual(dimension, "requests")

        # limit_mode 只影响软硬限提醒/拦截，不改变耗尽估算
        soft = governance.expected_exhaustion(
            {"max_requests": 100, "limit_mode": "soft"}, {"requests": 50}, now=now, period="month"
        )
        hard = governance.expected_exhaustion(
            {"max_requests": 100, "limit_mode": "hard"}, {"requests": 50}, now=now, period="month"
        )
        self.assertEqual(soft, hard)


class QuotaRoutesTests(PortalTestBase):
    async def test_read_quotas_adds_expected_exhaust_and_scopes(self):
        conn = sqlite3.connect(self.registry)
        conn.execute("UPDATE quota_policies SET max_requests=10 WHERE scope_kind='org' AND scope_id='org-a'")
        conn.commit(); conn.close()
        # read_quotas 当前周期用量按当前 UTC 日期汇总：usage_daily 日期取今天（相对当前周期），
        # 固定 now 仅用于预计耗尽时间估算，保证断言确定性。
        usage_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn = sqlite3.connect(self.usage)
        conn.execute("DELETE FROM usage_daily")
        conn.execute(
            "INSERT INTO usage_daily VALUES (?, 'org-a','internal','p-a','','k-a','m-alpha','p-a','e-alpha-chat',200,5,0,0,50,20,0,0,?)",
            (usage_day, usage_day + "T08:00:00Z"),
        )
        conn.commit(); conn.close()
        fixed = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        policies = governance.read_quotas(
            str(self.registry), str(self.admin), str(self.usage), now=fixed, offset_minutes=0
        )
        org_a = next(p for p in policies if p["scope_kind"] == "org" and p["scope_id"] == "org-a")
        self.assertEqual(org_a["usage"]["requests"], 5)
        self.assertEqual(org_a["remaining"]["requests"], 5)
        # 月度：12-01 到 12-15 12:00 过 14.5 天，剩 5 / 已用 5 -> 再 14.5 天 = 12-30 00:00Z
        self.assertEqual(org_a["expected_exhaust_at"], "2026-12-30T00:00:00Z")
        self.assertEqual(org_a["expected_exhaust_dimension"], "requests")
        # 无用量策略为 null
        org_b = next(p for p in policies if p["scope_kind"] == "org" and p["scope_id"] == "org-b")
        self.assertIsNone(org_b["expected_exhaust_at"])
        self.assertIsNone(org_b["expected_exhaust_dimension"])
        for policy in policies:
            self.assertIn("expected_exhaust_at", policy)
            self.assertIn("expected_exhaust_dimension", policy)

    async def test_list_quotas_scoped_for_bound_org_and_exposes_exhaust_fields(self):
        # 不受限平台超管看全部策略
        self.use_account(self.root_id, "internal")
        all_quotas = await self.client.get("/api/quotas")
        self.assertEqual(all_quotas.status_code, 200, all_quotas.text)
        all_scopes = {(p["scope_kind"], p["scope_id"]) for p in all_quotas.json()["policies"]}
        self.assertIn(("org", "org-a"), all_scopes)
        self.assertIn(("org", "org-b"), all_scopes)
        self.assertIn(("project", "p-b"), all_scopes)
        for policy in all_quotas.json()["policies"]:
            self.assertIn("expected_exhaust_at", policy)
            self.assertIn("expected_exhaust_dimension", policy)

        # 绑定 org-a 的 org_admin 只返回本组织相关策略，不泄露其它 scope_id
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        scoped = await self.client.get("/api/quotas")
        self.assertEqual(scoped.status_code, 200, scoped.text)
        scopes = {(p["scope_kind"], p["scope_id"]) for p in scoped.json()["policies"]}
        self.assertEqual(
            scopes,
            {
                ("org", "org-a"),
                ("team", "tm-a"),
                ("project", "p-a"),
                ("key", "k-a"),
                ("team_member", "tm-a:sub-a"),
            },
        )
        dumped = scoped.text
        for foreign in ("org-b", "p-b", "k-b", "tm-b"):
            self.assertNotIn('"' + foreign + '"', dumped)

        # 绑定 org-b 的 org_admin 只看到 org-b 与 p-b
        self.add_membership(self.ext2_id, "org-b", "org_admin")
        self.use_account(self.ext2_id, "external")
        other = await self.client.get("/api/quotas")
        self.assertEqual(other.status_code, 200, other.text)
        other_scopes = {(p["scope_kind"], p["scope_id"]) for p in other.json()["policies"]}
        self.assertEqual(other_scopes, {("org", "org-b"), ("project", "p-b")})

    async def test_quota_table_missing_and_registry_unreadable_degrade_to_empty_list(self):
        self.use_account(self.root_id, "internal")
        conn = sqlite3.connect(self.registry)
        conn.execute("DROP TABLE quota_policies")
        conn.commit(); conn.close()
        missing = await self.client.get("/api/quotas")
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertEqual(missing.json()["policies"], [])
        self.assertEqual(governance.read_quotas(str(self.registry), str(self.admin), str(self.usage)), [])

        with mock.patch.object(main, "REGISTRY_DB", ""):
            unconfigured = await self.client.get("/api/quotas")
        self.assertEqual(unconfigured.status_code, 200)
        self.assertEqual(unconfigured.json()["policies"], [])

        bad = Path(self.tmp.name) / "bad-registry.db"
        bad.write_text("not a sqlite database", encoding="utf-8")
        with mock.patch.object(main, "REGISTRY_DB", str(bad)):
            unreadable = await self.client.get("/api/quotas")
        self.assertEqual(unreadable.status_code, 200)
        self.assertEqual(unreadable.json()["policies"], [])

        # 绑定组织角色在库不可读时也降级为空列表，不泄露其他组织
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        with mock.patch.object(main, "REGISTRY_DB", str(bad)):
            scoped_unreadable = await self.client.get("/api/quotas")
        self.assertEqual(scoped_unreadable.status_code, 200)
        self.assertEqual(scoped_unreadable.json()["policies"], [])
