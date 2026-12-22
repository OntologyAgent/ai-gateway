"""V1.1 阶段 5：自然语言查账（M12.3）后端单测。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import billing_report
from server import costing
from server import main
from server import settlement
from server.auth import permissions
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.pricing import service as pricing
from server.subscriptions import service as subscription_service
from server.system import catalog_governance
from server.usage import summary as usage_summary


def _registry(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT, upstream_model TEXT,
            base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER, model_version TEXT,
            context_window INTEGER, max_output_tokens INTEGER
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);
        INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled)
            VALUES ('ep-anth', 'deepseek', 'm-shared', 'anthropic_messages', 'm-shared', 'https://api.deepseek.com', 'chat', 10, 1);
        INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled)
            VALUES ('ep-oai', 'deepseek', 'm-shared', 'openai_chat', 'm-shared', 'https://api.deepseek.com', 'chat', 5, 1);
        INSERT INTO settings (key, value) VALUES ('usage.day_offset', '+08:00');
        """
    )
    conn.commit()
    conn.close()


def _usage(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE usage_events (
            request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
            virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
            project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
            tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
            status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
            usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER,
            user_id TEXT, team_id TEXT, agent_id TEXT
        );
        CREATE INDEX idx_usage_ts ON usage_events(ts);
        CREATE TABLE usage_daily (
            day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL,
            application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL,
            provider TEXT NOT NULL, endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL,
            calls INTEGER NOT NULL, failed INTEGER NOT NULL, rejected INTEGER NOT NULL,
            tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL,
            not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
            PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
        );
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO usage_meta (key, value) VALUES ('day_offset_minutes', '480');
        """
    )
    rows = [
        ("e1", "2026-11-15T02:00:00Z", "o1", "p1", "api.deepseek.com", "m-shared", "ep-anth", 200, 1000, 200, 500, "captured"),
        ("e2", "2026-11-16T02:00:00Z", "o1", "p1", "api.deepseek.com", "m-shared", "ep-oai", 200, 1000, 200, 400, "captured"),
        ("e3", "2026-11-18T02:00:00Z", "o2", "p2", "deepseek", "m-unknown", "", 200, 100, 50, 0, "captured"),
        ("e4", "2026-11-19T02:00:00Z", "o1", "p1", "api.deepseek.com", "m-shared", "ep-anth", 200, 40, 60, None, "not_captured"),
    ]
    for rid, ts, org, project, provider, model, endpoint, status, ti, to, cached, state in rows:
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, tenant_id, org_id, org_kind, project_id, provider, model,"
            " endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, ts, "t1", org, "internal", project, provider, model, endpoint, status, ti, to, cached, state),
        )
    daily = [
        ("2026-12-01", "o1", "p1", "m-shared", "api.deepseek.com", "ep-anth", 200, 2, 1000, 200, 500, 0),
        ("2026-12-01", "o1", "p1", "m-shared", "api.deepseek.com", "ep-oai", 200, 1, 1000, 200, 400, 0),
        ("2026-12-02", "o2", "p2", "m-unknown", "deepseek", "", 200, 1, 100, 50, 0, 0),
    ]
    for day, org, project, model, provider, endpoint, status, calls, ti, to, cached, failed in daily:
        conn.execute(
            "INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, model,"
            " provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens,"
            " not_captured, last_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (day, org, "internal", project, "", "", model, provider, endpoint, status, calls, failed, 0, ti, to, cached, 0, day + "T00:00:00Z"),
        )
    conn.commit()
    conn.close()


def _price_row(**overrides):
    row = {
        "id": "p-anth", "version": 1, "provider_id": "deepseek", "model": "m-shared",
        "native_format": "anthropic_messages", "currency": "USD",
        "input_price_micros": 1_000_000, "output_price_micros": 2_000_000,
        "cache_read_price_micros": 200_000, "cache_write_price_micros": None,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "note": "基础价", "created_at": "2026-01-01T00:00:00Z", "change_id": "seed",
    }
    row.update(overrides)
    return row


class BillingReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.registry = root / "reg.db"
        self.admin = root / "admin.db"
        self.usage = root / "usage.db"
        _registry(self.registry)
        _usage(self.usage)
        AuthStore(self.admin).initialize()
        self.insert_price(id="p-anth", native_format="anthropic_messages")
        self.insert_price(id="p-oai", native_format="openai_chat")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def insert_price(self, **overrides) -> None:
        row = _price_row(**overrides)
        conn = sqlite3.connect(self.admin)
        conn.execute(
            f"INSERT INTO model_prices ({', '.join(pricing.PRICE_COLUMNS)}) "
            f"VALUES ({','.join('?' for _ in pricing.PRICE_COLUMNS)})",
            tuple(row.get(col) for col in pricing.PRICE_COLUMNS),
        )
        conn.commit()
        conn.close()

    def apply(self, ops, change_id="c-billing", reason="查账测试"):
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry), str(self.usage))

    def prepare_recompute(self) -> None:
        self.assertEqual(self.apply([{"op": "cost_recompute.run", "period": "2026-11"}], "c-billing-recompute")[0], 0)

    def prepare_locked_and_statement(self) -> None:
        self.prepare_recompute()
        doc = {
            "change_id": "c-billing-lock", "actor": "admin", "source_ip": "127.0.0.1",
            "reason": "锁账", "ops": [{"op": "cost_period.lock", "period": "2026-11"}],
        }
        code, report, detail = subscription_service.apply_change(
            doc, str(self.admin), str(self.registry), str(self.usage)
        )
        self.assertEqual(code, 0, detail or report)
        self.assertEqual(self.apply(
            [{"op": "settlement.generate", "period": "2026-11", "org_id": "o1"}], "c-billing-statement"
        )[0], 0)

    def query(self, **kwargs):
        return billing_report.cost_report(
            str(self.admin), str(self.usage), str(self.registry), offset_minutes=480, **kwargs
        )

    def test_recompute_source_matches_recompute_and_statement(self) -> None:
        self.prepare_locked_and_statement()
        runs = costing.list_cost_recompute_runs(str(self.admin), str(self.registry), "2026-11")
        latest = runs["latest"]
        report = self.query(period="2026-11", group_by="model", limit=10)
        self.assertEqual(report["source"], "recompute")
        self.assertFalse(report["estimated"])
        self.assertEqual(report["recompute_version"], 1)
        self.assertEqual(report["period_start"], "2026-10-31T16:00:00Z")
        self.assertEqual(report["period_end"], "2026-11-30T16:00:00Z")
        self.assertEqual(report["totals"]["calls"], latest["totals"]["calls"])
        self.assertEqual(report["totals"]["tokens_in"], latest["totals"]["tokens_in"])
        self.assertEqual(report["totals"]["tokens_out"], latest["totals"]["tokens_out"])
        self.assertEqual(report["totals"]["unpriced_calls"], latest["totals"]["unpriced_calls"])
        self.assertEqual(
            report["totals"]["by_currency"]["USD"],
            latest["totals"]["by_currency"]["USD"]["amount_micros"],
        )
        self.assertEqual(report["rows"][0]["id"], "m-shared")
        self.assertEqual(report["top_models"][0]["id"], "m-shared")
        # 与结算单 API 明细合计一致
        statement_row = settlement.list_statements(
            str(self.admin), str(self.registry), period="2026-11", org_id="o1"
        )["statements"][0]
        statement = settlement.get_statement(str(self.admin), statement_row["id"])
        snapshot = statement["snapshot"]
        self.assertEqual(
            snapshot["api"]["currency_totals"]["USD"]["amount_micros"],
            self.query(period="2026-11", org_id="o1", group_by="model")["totals"]["by_currency"]["USD"],
        )
        self.assertEqual(snapshot["api"]["currency_totals"]["USD"]["amount_micros"], 2580)

    def test_recompute_filters_and_top_models(self) -> None:
        self.prepare_recompute()
        report = self.query(period="2026-11", org_id="o1", project_id="p1", group_by="org", limit=10)
        self.assertEqual([row["id"] for row in report["rows"]], ["o1"])
        self.assertEqual(report["totals"]["calls"], 3)
        self.assertEqual(report["totals"]["unpriced_calls"], 1)
        self.assertAlmostEqual(report["totals"]["unpriced_ratio"], 100 / 2500, places=5)
        self.assertIn("未计价", report["unpriced_note"])
        self.assertEqual([row["id"] for row in report["top_models"]], ["m-shared"])
        self.assertEqual(report["top_models"][0]["by_currency"]["USD"], 2580)
        # model 过滤后只剩指定模型
        only_unknown = self.query(period="2026-11", model="m-unknown", group_by="model")
        self.assertEqual([row["id"] for row in only_unknown["rows"]], ["m-unknown"])
        self.assertEqual(only_unknown["totals"]["by_currency"], {})
        self.assertEqual(only_unknown["totals"]["unpriced_calls"], 1)
        # provider 分组可用
        by_provider = self.query(period="2026-11", group_by="provider")
        self.assertEqual([row["id"] for row in by_provider["rows"]], ["deepseek"])

    def test_usage_daily_estimate_matches_summary_and_spend(self) -> None:
        report = self.query(from_day="2026-12-01", to_day="2026-12-02", group_by="model", limit=10)
        self.assertEqual(report["source"], "usage_daily_estimate")
        self.assertTrue(report["estimated"])
        self.assertIn("估算", report["basis"])
        agg = usage_summary.aggregate(
            self.usage, from_day="2026-12-01", to_day="2026-12-02",
            group_by="model", offset_minutes=480,
        )
        spend = catalog_governance.spend_breakdown(
            str(self.usage), str(self.admin), registry_db=str(self.registry),
            from_day="2026-12-01", to_day="2026-12-02",
            group_by="model", offset_minutes=480, limit=10,
        )
        self.assertEqual(report["totals"]["calls"], agg["totals"]["calls"])
        self.assertEqual(report["totals"]["tokens_in"], agg["totals"]["tokens_in"])
        self.assertEqual(report["totals"]["tokens_out"], agg["totals"]["tokens_out"])
        self.assertEqual(report["totals"]["by_currency"]["USD"], spend["totals"]["spent_micros"])
        report_rows = {row["id"]: row for row in report["rows"]}
        spend_rows = {row["id"]: row for row in spend["rows"]}
        self.assertEqual(set(report_rows), set(spend_rows))
        for key, row in spend_rows.items():
            self.assertEqual(report_rows[key]["calls"], row["calls"])
            self.assertEqual(report_rows[key]["by_currency"].get("USD", 0), row["spent_micros"])
        # 过滤条件与用量汇总一致
        filtered = self.query(
            from_day="2026-12-01", to_day="2026-12-02", group_by="org", org_id="o1", limit=10
        )
        agg_org = usage_summary.aggregate(
            self.usage, from_day="2026-12-01", to_day="2026-12-02",
            group_by="org", offset_minutes=480, filters={"org": "o1"},
        )
        self.assertEqual(filtered["totals"]["calls"], agg_org["totals"]["calls"])
        self.assertEqual(filtered["totals"]["tokens_in"], agg_org["totals"]["tokens_in"])
        self.assertEqual([row["id"] for row in filtered["rows"]], ["o1"])

    def test_period_without_recompute_falls_back_with_basis(self) -> None:
        report = self.query(period="2026-12", group_by="model")
        self.assertEqual(report["source"], "usage_daily_estimate")
        self.assertTrue(report["estimated"])
        self.assertIn("尚无成本重算快照", report["basis"])
        self.assertEqual(report["from_day"], "2026-12-01")
        self.assertEqual(report["to_day"], "2026-12-31")
        self.assertEqual(report["totals"]["calls"], 4)
        self.assertEqual(report["totals"]["by_currency"]["USD"], 2080)

    def test_validation_errors(self) -> None:
        with self.assertRaises(ValueError):
            self.query(period="2026-13")
        with self.assertRaises(ValueError):
            self.query(period="2026-11", window_days=7)
        with self.assertRaises(ValueError):
            self.query(period="2026-11", group_by="key")
        with self.assertRaises(ValueError):
            self.query(period="2026-11", limit=0)

    def test_route_tool_permission_and_a2ui(self) -> None:
        self.prepare_recompute()
        self.assertEqual(permissions.classify_route("GET", "/api/costs/report"), ("action", "usage.summary.read"))
        self.assertEqual(permissions.tool_action("cost_report"), "usage.summary.read")
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), \
             mock.patch.object(main, "REGISTRY_DB", str(self.registry)), \
             mock.patch.object(main, "USAGE_DB", str(self.usage)), \
             mock.patch.object(main, "_usage_offset_minutes", return_value=480):
            dispatched = chat_tools.dispatch(
                "cost_report",
                {"period": "2026-11", "org_id": "o1", "group_by": "model"},
                role="platform_admin",
            )
        self.assertTrue(dispatched["ok"])
        self.assertEqual(dispatched["source"], "recompute")
        self.assertEqual(dispatched["totals"]["by_currency"]["USD"], 2580)
        blocks, diag = chat_a2ui.blocks_for_tool("cost_report", dispatched, "p")
        self.assertEqual(diag, [])
        tables = [block for block in blocks if block["component"] == "Table"]
        self.assertGreaterEqual(len(tables), 2)
        self.assertIn("成本查账", tables[0]["title"])
        self.assertEqual(tables[0]["rows"][0][0], "m-shared")
        self.assertTrue(any("USD" in row[-2] for row in tables[0]["rows"]))
        self.assertTrue(any(block["component"] == "Text" for block in blocks))


if __name__ == "__main__":
    unittest.main()
