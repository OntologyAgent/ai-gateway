"""用量日汇总查询模块单测（M5.2 / M5.3）。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from server.usage import summary as us

TODAY = date(2026, 12, 15)

SCHEMA = """CREATE TABLE usage_daily (
    day TEXT NOT NULL,
    org_id TEXT NOT NULL,
    org_kind TEXT NOT NULL,
    project_id TEXT NOT NULL,
    application_id TEXT NOT NULL,
    virtual_key_id TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint_id TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    rejected INTEGER NOT NULL,
    tokens_in INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL,
    not_captured INTEGER NOT NULL,
    last_ts TEXT NOT NULL,
    PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
)"""

ROWS = [
    # day, org, kind, project, app, key, model, provider, endpoint, status, calls, failed, rejected, tin, tout, cached, nc, last_ts
    ("2026-12-15", "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 200, 3, 0, 0, 30, 15, 2, 0, "2026-12-15T09:00:00Z"),
    ("2026-12-15", "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 500, 1, 1, 0, 5, 0, 0, 0, "2026-12-15T10:00:00Z"),
    ("2026-12-15", "org-b", "external", "", "", "k2", "m-alpha", "deepseek", "ep2", 401, 2, 0, 2, 7, 3, 1, 1, "2026-12-15T08:00:00Z"),
    ("2026-12-15", "", "", "", "", "k3", "m-beta", "", "", 200, 1, 0, 0, 1, 1, 0, 0, "2026-12-15T07:00:00Z"),
    ("2026-12-14", "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 200, 4, 0, 0, 40, 20, 2, 0, "2026-12-14T09:00:00Z"),
    ("2026-12-02", "org-b", "external", "", "", "k2", "m-beta", "deepseek", "ep2", 429, 1, 0, 1, 2, 2, 0, 0, "2026-12-02T09:00:00Z"),
    ("2026-11-28", "org-b", "external", "", "", "k2", "m-alpha", "deepseek", "ep2", 200, 6, 0, 0, 60, 30, 0, 0, "2026-11-28T09:00:00Z"),
]


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "usage.db"
        conn = sqlite3.connect(self.db)
        conn.execute(SCHEMA)
        conn.executemany(
            "INSERT INTO usage_daily VALUES (" + ",".join("?" * 18) + ")",
            ROWS,
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_summary_reads_daily_table_and_returns_compat_fields(self):
        out = us.summary(self.db, window_days=1, today=TODAY)
        self.assertEqual(out["from_day"], "2026-12-15")
        self.assertEqual(out["to_day"], "2026-12-15")
        self.assertEqual(out["window_days"], 1)
        self.assertEqual(out["window_hours"], 24)
        self.assertEqual(out["total"], 7)
        self.assertEqual(out["failed"], 1)
        self.assertEqual(out["rejected"], 2)
        self.assertEqual(out["tokens_in"], 43)
        self.assertEqual(out["tokens_out"], 19)
        self.assertEqual(out["cached_tokens"], 3)
        self.assertEqual(out["not_captured"], 1)
        self.assertEqual(out["last_event_at"], "2026-12-15T10:00:00Z")
        self.assertEqual(out["by_status"], {"200": 4, "401": 2, "500": 1})
        self.assertEqual(out["by_endpoint"][0], {"endpoint_id": "ep1", "total": 4, "failed": 1})
        self.assertIn({"endpoint_id": None, "total": 1, "failed": 0}, out["by_endpoint"])
        self.assertEqual(out["stored_events"], 18)

    def test_summary_availability_and_error_rates(self):
        out = us.summary(self.db, window_days=1, today=TODAY)
        self.assertEqual(out["availability_rate"], round(6 / 7, 4))
        self.assertEqual(out["error_rate"], round(3 / 7, 4))
        empty = us.summary(self.db, window_days=1, today=date(2026, 12, 20))
        self.assertEqual(empty["total"], 0)
        self.assertIsNone(empty["availability_rate"])
        self.assertIsNone(empty["error_rate"])

    def test_summary_window_hours_maps_to_days(self):
        out = us.summary(self.db, window_hours=168, today=TODAY)
        self.assertEqual(out["window_days"], 7)
        self.assertEqual(out["from_day"], "2026-12-09")
        self.assertEqual(out["total"], 11)
        self.assertEqual(out["tokens_in"], 83)

        legacy = us.summary(self.db, window_hours=24, today=TODAY)
        self.assertEqual(legacy["window_days"], 1)
        self.assertEqual(legacy["total"], 7)

    def test_aggregate_single_and_multi_dims(self):
        out = us.aggregate(self.db, window_days=1, group_by="org", today=TODAY)
        self.assertEqual(out["group_by"], ["org"])
        self.assertEqual(out["total_groups"], 3)
        labels = [r["label"] for r in out["rows"]]
        self.assertEqual(labels[0], "org-a")
        self.assertIn("(未归属)", labels)
        self.assertEqual(out["totals"]["calls"], 7)
        self.assertEqual(out["rows"][0]["calls"], 4)
        self.assertEqual(out["rows"][0]["group"], {"org": "org-a"})
        self.assertFalse(out["truncated"])

        multi = us.aggregate(self.db, window_days=1, group_by="org,model", today=TODAY)
        self.assertEqual(multi["group_by"], ["org", "model"])
        pairs = {(r["group"]["org"], r["group"]["model"]) for r in multi["rows"]}
        self.assertEqual(pairs, {("org-a", "m-alpha"), ("org-b", "m-alpha"), (None, "m-beta")})
        self.assertEqual(multi["total_groups"], 3)

    def test_aggregate_filters_dates_limit_and_totals(self):
        filtered = us.aggregate(
            self.db, window_days=7, group_by="model", filters={"org": "org-b"}, today=TODAY
        )
        self.assertEqual(filtered["rows"][0]["label"], "m-alpha")
        self.assertEqual(filtered["totals"]["calls"], 2)
        self.assertEqual(filtered["filters"], {"org": "org-b"})

        status = us.aggregate(self.db, window_days=1, group_by="org", filters={"status": 500}, today=TODAY)
        self.assertEqual(status["totals"]["calls"], 1)
        self.assertEqual(status["totals"]["failed"], 1)

        limited = us.aggregate(self.db, window_days=1, group_by="org", limit=1, today=TODAY)
        self.assertEqual(len(limited["rows"]), 1)
        self.assertEqual(limited["total_groups"], 3)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["totals"]["calls"], 7)

        explicit = us.aggregate(
            self.db, from_day="2026-11-01", to_day="2026-12-15", group_by="model", today=TODAY
        )
        self.assertEqual(explicit["from_day"], "2026-11-01")
        self.assertEqual(explicit["to_day"], "2026-12-15")
        self.assertEqual(explicit["window_days"], 45)
        self.assertEqual(explicit["totals"]["calls"], 18)

    def test_invalid_parameters_raise_422_code(self):
        bad_calls = [
            lambda: us.aggregate(self.db, group_by="region", today=TODAY),
            lambda: us.aggregate(self.db, window_days=0, today=TODAY),
            lambda: us.aggregate(self.db, window_days=367, today=TODAY),
            lambda: us.aggregate(self.db, window_hours=0, today=TODAY),
            lambda: us.aggregate(self.db, from_day="2026-13-01", to_day="2026-12-15", today=TODAY),
            lambda: us.aggregate(self.db, from_day="2026-12-16", to_day="2026-12-15", today=TODAY),
            lambda: us.aggregate(self.db, from_day="2025-01-01", to_day="2026-12-15", today=TODAY),
            lambda: us.aggregate(self.db, from_day="2026-12-15", today=TODAY),
            lambda: us.aggregate(self.db, limit=0, today=TODAY),
            lambda: us.aggregate(self.db, limit=201, today=TODAY),
            lambda: us.aggregate(self.db, filters={"status": "abc"}, today=TODAY),
            lambda: us.aggregate(self.db, filters={"status": 999}, today=TODAY),
            lambda: us.aggregate(self.db, filters={"nope": "x"}, today=TODAY),
        ]
        for call in bad_calls:
            with self.assertRaises(us.UsageSummaryError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, "invalid_parameters", str(ctx.exception))

    def test_missing_usage_or_daily_table_fails_closed(self):
        with self.assertRaises(us.UsageSummaryError) as ctx:
            us.summary(Path(self.tmp.name) / "nope.db", today=TODAY)
        self.assertEqual(ctx.exception.code, "usage_db_not_configured")
        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(us.UsageSummaryError) as ctx:
            us.summary(empty, today=TODAY)
        self.assertEqual(ctx.exception.code, "usage_summary_not_ready")
        with self.assertRaises(us.UsageSummaryError) as ctx:
            us.aggregate(empty, group_by="org", today=TODAY)
        self.assertEqual(ctx.exception.code, "usage_summary_not_ready")

    def test_facets_key_usage_and_impact_queries(self):
        f = us.facets(self.db)
        self.assertEqual(f["orgs"][0], {"id": "org-b", "total": 9})
        self.assertIn({"id": "org-a", "total": 8}, f["orgs"])
        self.assertEqual([m["id"] for m in f["models"]], ["m-alpha", "m-beta"])
        self.assertIn({"code": 200, "total": 14}, f["statuses"])

        usage = us.key_usage(self.db, ["k1", "k2"], window_days=30, today=TODAY)
        self.assertEqual(usage["last_used"]["k1"], "2026-12-15T10:00:00Z")
        self.assertEqual(usage["last_used"]["k2"], "2026-12-15T08:00:00Z")
        self.assertEqual(usage["monthly"]["k1"], {"virtual_key_id": "k1", "calls": 8, "tokens_in": 75, "tokens_out": 35})
        self.assertEqual(usage["monthly"]["k2"]["calls"], 3)

        impact = us.impact_models(self.db, ["m-alpha"], window_days=30, today=TODAY)
        self.assertEqual(impact["keys"], 2)
        self.assertEqual(impact["calls"], 16)
        orgs = {row["org_id"]: row for row in impact["organizations"]}
        self.assertEqual(orgs["org-a"], {"org_id": "org-a", "org_kind": "internal", "keys": 1, "calls": 8})
        self.assertEqual(orgs["org-b"]["keys"], 1)
        self.assertEqual(us.impact_org_calls(self.db, ["org-a"], window_days=30, today=TODAY), 8)
        self.assertEqual(us.impact_key_calls(self.db, ["k2"], window_days=30, today=TODAY), 9)

    def test_query_module_never_references_event_table(self):
        source = Path(us.__file__).read_text(encoding="utf-8")
        self.assertNotIn("usage_" + "events", source)

    def test_offset_parsing_and_labels(self):
        self.assertEqual(us.parse_offset_minutes("UTC"), 0)
        self.assertEqual(us.parse_offset_minutes("+08:00"), 480)
        self.assertEqual(us.parse_offset_minutes("UTC-05:30"), -330)
        self.assertIsNone(us.parse_offset_minutes("Asia/Shanghai"))
        self.assertIsNone(us.parse_offset_minutes("+14:01"))
        self.assertEqual(us.normalize_offset(480), "+08:00")
        self.assertEqual(us.normalize_offset(0), "UTC")
        self.assertEqual(us.offset_label(480), "UTC+08:00")
        self.assertEqual(us.offset_label(0), "UTC")

    def test_summary_returns_timezone_fields_and_honours_meta(self):
        # 旧库没有 usage_meta：非 0 偏移按「待重算」失败关闭
        with self.assertRaises(us.UsageSummaryError) as ctx:
            us.summary(self.db, window_days=1, today=TODAY, offset_minutes=480)
        self.assertEqual(ctx.exception.code, "usage_summary_rebuild_required")
        # UTC 口径（meta 缺省按 0）返回时区字段
        out = us.summary(self.db, window_days=1, today=TODAY, offset_minutes=0)
        self.assertEqual(out["timezone_offset_minutes"], 0)
        self.assertEqual(out["timezone_label"], "UTC")

    def test_meta_matching_offset_allows_queries_and_registry_reader(self):
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO usage_meta VALUES ('day_offset_minutes', '480')")
        conn.commit()
        conn.close()
        out = us.aggregate(self.db, window_days=1, group_by="org", today=TODAY, offset_minutes=480)
        self.assertEqual(out["timezone_label"], "UTC+08:00")
        self.assertEqual(out["totals"]["calls"], 7)
        # 未按新时区生成时失败关闭
        with self.assertRaises(us.UsageSummaryError) as ctx:
            us.aggregate(self.db, window_days=1, group_by="org", today=TODAY, offset_minutes=0)
        self.assertEqual(ctx.exception.code, "usage_summary_rebuild_required")
        self.assertEqual(us.stored_day_offset(self.db), 480)

        registry = Path(self.tmp.name) / "registry.db"
        rconn = sqlite3.connect(registry)
        rconn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        rconn.execute("INSERT INTO settings VALUES ('usage.day_offset', '+08:00')")
        rconn.commit()
        rconn.close()
        self.assertEqual(us.reporting_offset_minutes(registry), 480)
        self.assertEqual(us.registry_day_offset_raw(registry), "+08:00")
        self.assertEqual(us.reporting_offset_minutes(Path(self.tmp.name) / "none.db"), 0)



SCHEMA_V2 = """CREATE TABLE usage_daily (
    day TEXT NOT NULL,
    org_id TEXT NOT NULL,
    org_kind TEXT NOT NULL,
    project_id TEXT NOT NULL,
    application_id TEXT NOT NULL,
    virtual_key_id TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint_id TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    rejected INTEGER NOT NULL,
    tokens_in INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL,
    not_captured INTEGER NOT NULL,
    last_ts TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    team_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, model, provider, endpoint_id, status_code)
)"""

ROWS_V2 = [
    # day, org, kind, project, app, key, model, provider, ep, status, calls, failed, rejected, tin, tout, cached, nc, last_ts, user, team, agent
    ("2026-12-15", "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 200, 3, 0, 0, 30, 15, 0, 0, "2026-12-15T09:00:00Z", "u1", "tm1", ""),
    ("2026-12-15", "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 200, 1, 0, 0, 10, 5, 0, 0, "2026-12-15T10:00:00Z", "u1", "tm2", ""),
    ("2026-12-15", "org-a", "internal", "p1", "app1", "k2", "m-alpha", "deepseek", "ep1", 200, 1, 0, 0, 10, 5, 0, 0, "2026-12-15T11:00:00Z", "", "tm1", ""),
    ("2026-12-15", "org-a", "internal", "", "", "k3", "m-alpha", "deepseek", "ep1", 200, 1, 0, 0, 5, 5, 0, 0, "2026-12-15T12:00:00Z", "", "", "a1"),
]


class NewDimensionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "usage.db"
        conn = sqlite3.connect(self.db)
        conn.execute(SCHEMA_V2)
        conn.executemany(
            "INSERT INTO usage_daily VALUES (" + ",".join("?" * 21) + ")",
            ROWS_V2,
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_group_by_user_team_and_agent(self):
        teams = us.aggregate(self.db, window_days=1, group_by="team", today=TODAY)
        rows = {r["group"]["team"]: r["calls"] for r in teams["rows"]}
        self.assertEqual(rows, {"tm1": 4, "tm2": 1, None: 1})
        self.assertEqual(teams["totals"]["calls"], 6)

        multi = us.aggregate(
            self.db, window_days=1, group_by="user,team", today=TODAY
        )
        pairs = {
            (r["group"]["user"], r["group"]["team"])
            for r in multi["rows"]
        }
        self.assertEqual(
            pairs,
            {("u1", "tm1"), ("u1", "tm2"), (None, "tm1"), (None, None)},
        )

        agent = us.aggregate(self.db, window_days=1, group_by="agent", today=TODAY)
        self.assertIn({"agent": "a1"}, [r["group"] for r in agent["rows"]])

    def test_group_by_day_for_trend(self):
        out = us.aggregate(
            self.db,
            from_day="2026-12-15",
            to_day="2026-12-15",
            group_by="day",
            filters={"team": "tm1"},
            today=TODAY,
        )
        self.assertEqual(out["group_by"], ["day"])
        self.assertEqual(len(out["rows"]), 1)
        self.assertEqual(out["rows"][0]["group"], {"day": "2026-12-15"})
        self.assertEqual(out["rows"][0]["calls"], 4)
        self.assertEqual(out["totals"]["calls"], 4)

    def test_filters_on_new_dimensions(self):
        for name, value, expected_calls in [
            ("user", "u1", 4),
            ("team", "tm1", 4),
            ("agent", "a1", 1),
        ]:
            out = us.aggregate(
                self.db, window_days=1, group_by="org", filters={name: value}, today=TODAY
            )
            self.assertEqual(out["totals"]["calls"], expected_calls, name)
            self.assertEqual(out["filters"], {name: value})

        summary = us.summary(self.db, window_days=1, filters={"team": "tm1"}, today=TODAY)
        self.assertEqual(summary["total"], 4)
        facets = us.facets(self.db, filters={"user": "u1"})
        self.assertEqual(facets["orgs"], [{"id": "org-a", "total": 4}])


if __name__ == "__main__":
    unittest.main()


class SpendBreakdownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.usage = root / "usage.db"
        self.admin = root / "admin.db"
        conn = sqlite3.connect(self.usage)
        conn.execute(SCHEMA)
        conn.executemany("INSERT INTO usage_daily VALUES (" + ",".join("?" * 18) + ")", ROWS)
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "CREATE TABLE model_prices (id TEXT, version INTEGER, model TEXT, input_price_micros INTEGER, "
            "output_price_micros INTEGER, cache_read_price_micros INTEGER)"
        )
        conn.execute(
            "INSERT INTO model_prices VALUES ('p1', 1, 'm-alpha', 1000000, 2000000, 500000)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_spend_breakdown_estimates_cost_and_ranks(self):
        from server.system import catalog_governance as cg

        out = cg.spend_breakdown(
            str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15",
            group_by="model", limit=10,
        )
        rows = {row["id"]: row for row in out["rows"]}
        self.assertEqual(set(rows), {"m-alpha", "m-beta"})
        self.assertEqual(rows["m-alpha"]["spent_micros"], 76)
        self.assertEqual(rows["m-alpha"]["calls"], 6)
        self.assertEqual(rows["m-beta"]["spent_micros"], 0)
        self.assertEqual(rows["m-beta"]["unpriced_tokens"], 2)
        self.assertEqual(out["rows"][0]["id"], "m-alpha")
        self.assertEqual(out["totals"]["spent_micros"], 76)

        top1 = cg.spend_breakdown(
            str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15",
            group_by="model", limit=1,
        )
        self.assertEqual(len(top1["rows"]), 1)
        self.assertTrue(top1["truncated"])
        with self.assertRaises(us.UsageSummaryError):
            cg.spend_breakdown(
                str(self.usage), str(self.admin), group_by="bogus",
                from_day="2026-12-15", to_day="2026-12-15",
            )


class UnpricedBreakdownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.usage = root / "usage.db"
        self.admin = root / "admin.db"
        conn = sqlite3.connect(self.usage)
        conn.execute(SCHEMA)
        conn.executemany("INSERT INTO usage_daily VALUES (" + ",".join("?" * 18) + ")", ROWS)
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-12-15", "org-c", "internal", "", "", "k9", "m-alpha", "", "", 502, 3, 3, 0, 0, 0, 0, 0, "2026-12-15T11:00:00Z"),
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "CREATE TABLE model_prices (id TEXT, version INTEGER, model TEXT, input_price_micros INTEGER, "
            "output_price_micros INTEGER, cache_read_price_micros INTEGER)"
        )
        conn.execute("INSERT INTO model_prices VALUES ('p1', 1, 'm-alpha', 1000000, 2000000, 500000)")
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unpriced_breakdown_classifies_reasons_and_totals(self):
        from server.system import catalog_governance as cg

        out = cg.unpriced_breakdown(
            str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15", group_by="model",
        )
        totals = out["totals"]
        self.assertEqual(totals["calls"], 10)
        self.assertEqual(totals["tokens"], 62)
        self.assertEqual(totals["unpriced_tokens"], 2)
        self.assertEqual(totals["unpriced_calls"], 5)
        self.assertEqual(totals["unpriced_ratio"], round(2 / 62, 6))
        self.assertEqual(totals["by_reason"], {"missing_price": 1, "missing_tokens": 1, "missing_endpoint": 3})
        rows = {row["id"]: row for row in out["rows"]}
        self.assertEqual(set(rows), {"m-alpha", "m-beta"})
        self.assertEqual(out["rows"][0]["id"], "m-beta")
        self.assertEqual(rows["m-beta"]["reasons"], ["missing_price"])
        self.assertEqual(rows["m-beta"]["unpriced_calls"], 1)
        self.assertEqual(rows["m-beta"]["unpriced_tokens"], 2)
        self.assertEqual(rows["m-beta"]["unpriced_ratio"], 1.0)
        self.assertEqual(rows["m-alpha"]["reasons"], ["missing_tokens", "missing_endpoint"])
        self.assertEqual(rows["m-alpha"]["unpriced_calls"], 4)
        self.assertEqual(rows["m-alpha"]["unpriced_tokens"], 0)
        self.assertEqual(rows["m-alpha"]["by_reason"], {"missing_price": 0, "missing_tokens": 1, "missing_endpoint": 3})
        self.assertEqual(out["total_groups"], 2)
        self.assertFalse(out["truncated"])

    def test_unpriced_breakdown_reason_filter_and_grouping(self):
        from server.system import catalog_governance as cg

        price_only = cg.unpriced_breakdown(
            str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15",
            group_by="model", reason="missing_price",
        )
        self.assertEqual([row["id"] for row in price_only["rows"]], ["m-beta"])
        endpoint_only = cg.unpriced_breakdown(
            str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15",
            group_by="model", reason="missing_endpoint",
        )
        self.assertEqual([row["id"] for row in endpoint_only["rows"]], ["m-alpha"])
        by_org = cg.unpriced_breakdown(
            str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15", group_by="org",
        )
        self.assertEqual({row["id"] for row in by_org["rows"]}, {"", "org-b", "org-c"})
        self.assertEqual(by_org["rows"][0]["id"], "")
        self.assertEqual(by_org["totals"]["unpriced_calls"], 5)

    def test_unpriced_breakdown_rejects_bad_parameters_and_missing_dimension(self):
        from server.system import catalog_governance as cg
        from server.usage import summary as us

        for kwargs in ({"group_by": "bogus"}, {"reason": "bogus"}, {"limit": 0}):
            with self.assertRaises(us.UsageSummaryError):
                cg.unpriced_breakdown(
                    str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15", **kwargs,
                )
        legacy = cg.unpriced_breakdown(
            str(self.usage), str(self.admin), from_day="2026-12-15", to_day="2026-12-15", group_by="user",
        )
        self.assertEqual(legacy["rows"], [])
        self.assertEqual(legacy["totals"]["calls"], 0)
