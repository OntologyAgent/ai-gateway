"""V1.1 阶段 3：统一时区 / 账期切分（M13.5）与成本重算（M5.5）后端单测。"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import costing
from server import main
from server.auth import permissions
from server.auth.store import SCHEMA_VERSION, AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.pricing import service as pricing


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
        """
    )
    rows = [
        ("e1", "2026-11-15T02:00:00Z", "o1", "p1", "api.deepseek.com", "m-shared", "ep-anth", 200, 1000, 200, 500, "captured"),
        ("e2", "2026-11-16T02:00:00Z", "o1", "p1", "api.deepseek.com", "m-shared", "ep-oai", 200, 1000, 200, 400, "captured"),
        ("e3", "2026-11-18T02:00:00Z", "o2", "p2", "deepseek", "m-unknown", "", 200, 100, 50, 0, "captured"),
        ("e4", "2026-11-19T02:00:00Z", "o1", "p1", "deepseek", "m-shared", "ep-anth", 200, None, None, None, "not_captured"),
        ("e5", "2026-11-30T15:59:59Z", "o1", "p1", "api.deepseek.com", "m-shared", "ep-anth", 200, 100, 0, 0, "captured"),
        ("e6", "2026-11-30T16:00:00Z", "o2", "p2", "api.deepseek.com", "m-shared", "ep-anth", 200, 999, 0, 0, "captured"),
    ]
    for rid, ts, org, project, provider, model, endpoint, status, ti, to, cached, state in rows:
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, tenant_id, org_id, org_kind, project_id, provider, model,"
            " endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, ts, "t1", org, "internal", project, provider, model, endpoint, status, ti, to, cached, state),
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


class CostPureFunctionTests(unittest.TestCase):
    def test_period_token_semantics_anthropic_vs_openai(self) -> None:
        price = {
            "input_price_micros": 1_000_000,
            "output_price_micros": 2_000_000,
            "cache_read_price_micros": 200_000,
        }
        # Anthropic：tokens_in 不含缓存读，缓存读单独加
        self.assertEqual(
            costing.cost_numerator(price, 1000, 200, 500, "anthropic_messages"),
            1000 * 1_000_000 + 500 * 200_000 + 200 * 2_000_000,
        )
        # OpenAI：tokens_in 含缓存读，算输入前先扣缓存
        self.assertEqual(
            costing.cost_numerator(price, 1000, 200, 400, "openai_chat"),
            600 * 1_000_000 + 400 * 200_000 + 200 * 2_000_000,
        )
        # 协议未知按 OpenAI 语义兜底；缓存数不超过输入
        self.assertEqual(
            costing.cost_numerator(price, 1000, 0, 5000, ""),
            0 * 1_000_000 + 1000 * 200_000,
        )
        self.assertEqual(costing.cost_numerator(price, 0, 0, 0, "openai_responses"), 0)


class CostRecomputeTests(unittest.TestCase):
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

    def insert_price(self, **overrides) -> dict:
        row = _price_row(**overrides)
        conn = sqlite3.connect(self.admin)
        conn.execute(
            f"INSERT INTO model_prices ({', '.join(pricing.PRICE_COLUMNS)}) "
            f"VALUES ({','.join('?' for _ in pricing.PRICE_COLUMNS)})",
            tuple(row.get(col) for col in pricing.PRICE_COLUMNS),
        )
        conn.commit()
        conn.close()
        return row

    def plan(self, ops, change_id="c-recompute-plan"):
        return pricing.plan_price_change(list(ops), change_id, str(self.admin), str(self.registry), str(self.usage))

    def apply(self, ops, change_id="c-recompute-1", reason="重算测试"):
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry), str(self.usage))

    def test_schema_v9_tables_and_idempotent_migration(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 10)
        conn = sqlite3.connect(self.admin)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("cost_recompute_runs", tables)
        conn.execute("DROP TABLE cost_recompute_runs")
        conn.execute("PRAGMA user_version=8")
        conn.commit()
        conn.close()
        AuthStore(self.admin).initialize()
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.admin)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("cost_recompute_runs", tables)
        finally:
            conn.close()

    def test_plan_apply_replay_period_bounds_currency_and_audit(self) -> None:
        op = {"op": "cost_recompute.run", "period": "2026-11", "note": "首次重算"}
        planned = self.plan([op], "c-recompute-plan")
        self.assertEqual(planned[0], 0, planned)
        report = planned[1]
        self.assertTrue(report["ok"])
        self.assertFalse(report["reload_required"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "cost_recompute.run")
        self.assertEqual(change["id"], "2026-11")
        after = change["after"]
        self.assertEqual(after["day_offset_minutes"], 480)
        self.assertEqual(after["period_start"], "2026-10-31T16:00:00Z")
        self.assertEqual(after["period_end"], "2026-11-30T16:00:00Z")
        self.assertEqual(after["totals"]["event_count"], 5)
        self.assertEqual(after["totals"]["priced_events"], 3)
        self.assertEqual(after["totals"]["unpriced_events"], 2)
        self.assertEqual(after["totals"]["unpriced_tokens"], 150)
        self.assertEqual(after["totals"]["by_reason"], {"missing_price": 1, "missing_tokens": 1})
        self.assertEqual(after["totals"]["by_currency"]["USD"]["amount_micros"], 2680)
        self.assertEqual(after["diff"]["baseline"], "none")
        # plan 不写库
        conn = sqlite3.connect(self.admin)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cost_recompute_runs").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM billing_periods").fetchone()[0], 0)
        finally:
            conn.close()

        code, report2, detail = self.apply([op], "c-recompute-1")
        self.assertEqual(code, 0, detail)
        self.assertTrue(report2["ok"])
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            runs = [dict(row) for row in conn.execute("SELECT * FROM cost_recompute_runs ORDER BY version").fetchall()]
            self.assertEqual(len(runs), 1)
            run = runs[0]
            self.assertEqual(run["period"], "2026-11")
            self.assertEqual(run["version"], 1)
            self.assertIsNone(run["before_run_id"])
            self.assertEqual(run["note"], "首次重算")
            self.assertEqual(run["day_offset_minutes"], 480)
            period_row = dict(conn.execute("SELECT * FROM billing_periods WHERE period='2026-11'").fetchone())
            self.assertEqual(period_row["day_offset_minutes"], 480)
            self.assertEqual(period_row["status"], "open")
            audit = conn.execute("SELECT category, ops_json FROM pricing_changes WHERE change_id='c-recompute-1'").fetchone()
            self.assertIsNotNone(audit)
            self.assertEqual(audit["category"], "price")
            self.assertIn("cost_recompute.run", audit["ops_json"])
        finally:
            conn.close()
        listed = costing.list_cost_recompute_runs(str(self.admin), str(self.registry), "2026-11")
        self.assertEqual(listed["status"], "open")
        self.assertEqual(listed["day_offset_minutes"], 480)
        self.assertEqual(listed["period_start"], "2026-10-31T16:00:00Z")
        self.assertEqual(listed["latest"]["version"], 1)
        self.assertEqual(listed["latest"]["totals"]["by_currency"]["USD"]["amount_micros"], 2680)
        lines = listed["latest"]["lines"]
        anth = next(line for line in lines if line["endpoint_id"] == "ep-anth" and line["priced"])
        self.assertEqual(anth["cost_micros"], 1600)
        self.assertEqual(anth["calls"], 2)
        self.assertEqual(anth["tokens_in"], 1100)
        self.assertEqual(anth["cached_tokens"], 500)
        oai = next(line for line in lines if line["endpoint_id"] == "ep-oai" and line["priced"])
        self.assertEqual(oai["cost_micros"], 1080)
        missing_price = next(line for line in lines if line["model"] == "m-unknown")
        self.assertFalse(missing_price["priced"])
        self.assertEqual(missing_price["unpriced_tokens"], 150)
        self.assertIn("missing_price", missing_price["reasons"])
        missing_tokens = next(line for line in lines if not line["priced"] and line["model"] == "m-shared")
        self.assertIn("missing_tokens", missing_tokens["reasons"])

    def test_second_recompute_records_before_after_diff_and_locked_rejects(self) -> None:
        op = {"op": "cost_recompute.run", "period": "2026-11"}
        self.assertEqual(self.apply([op], "c-recompute-1")[0], 0)
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        first = dict(conn.execute("SELECT * FROM cost_recompute_runs").fetchone())
        conn.close()

        # 改价：关闭 v1，新增 v2（双倍输入 / 输出 / 缓存读价）
        conn = sqlite3.connect(self.admin)
        conn.execute("UPDATE model_prices SET effective_to='2026-11-15T00:00:00Z' WHERE id='p-anth' AND version=1")
        v2 = _price_row(
            version=2, effective_from="2026-11-15T00:00:00Z",
            input_price_micros=2_000_000, output_price_micros=4_000_000, cache_read_price_micros=400_000,
        )
        conn.execute(
            f"INSERT INTO model_prices ({', '.join(pricing.PRICE_COLUMNS)}) VALUES ({','.join('?' for _ in pricing.PRICE_COLUMNS)})",
            tuple(v2.get(col) for col in pricing.PRICE_COLUMNS),
        )
        conn.commit()
        conn.close()

        code, report, detail = self.apply([op], "c-recompute-2")
        self.assertEqual(code, 0, detail)
        after = report["changes"][0]["after"]
        self.assertEqual(after["totals"]["by_currency"]["USD"]["amount_micros"], 4280)
        self.assertEqual(after["diff"]["baseline"], "previous")
        self.assertEqual(after["diff"]["by_currency"]["USD"]["amount_delta_micros"], 1600)
        self.assertEqual(after["diff"]["changed_lines"], 1)
        self.assertEqual(len(after["diff"]["diff_lines"]), 1)
        self.assertEqual(after["diff"]["diff_lines"][0]["delta"]["cost_micros"], 1600)
        listed = costing.list_cost_recompute_runs(str(self.admin), str(self.registry), "2026-11")
        self.assertEqual(listed["latest"]["version"], 2)
        self.assertEqual(listed["latest"]["before_run_id"], first["id"])
        self.assertEqual([row["version"] for row in listed["runs"]], [2, 1])

        # 锁定账期后拒绝重算，且不再新增 run
        conn = sqlite3.connect(self.admin)
        conn.execute("UPDATE billing_periods SET status='locked' WHERE period='2026-11'")
        conn.commit()
        conn.close()
        planned = self.plan([op], "c-recompute-locked")
        self.assertFalse(planned[1]["ok"])
        self.assertIn("锁定", "；".join(planned[1]["errors"]))
        code2, report2, _ = self.apply([op], "c-recompute-locked")
        self.assertEqual(code2, 2)
        self.assertFalse(report2["ok"])
        conn = sqlite3.connect(self.admin)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cost_recompute_runs").fetchone()[0], 2)
        finally:
            conn.close()

    def test_validation_errors_and_missing_usage_db(self) -> None:
        bad = self.plan([{"op": "cost_recompute.run", "period": "2026-13"}])
        self.assertFalse(bad[1]["ok"])
        self.assertIn("YYYY-MM", "；".join(bad[1]["errors"]))
        bad_note = self.plan([{"op": "cost_recompute.run", "period": "2026-11", "note": "x" * 257}])
        self.assertFalse(bad_note[1]["ok"])
        self.assertIn("256", "；".join(bad_note[1]["errors"]))
        missing = pricing.plan_price_change(
            [{"op": "cost_recompute.run", "period": "2026-11"}], "c-missing",
            str(self.admin), str(self.registry), str(self.admin) + ".nope",
        )
        # 用量库不存在时计划失败关闭
        self.assertNotEqual(missing[0], 0)

    def test_read_routes_and_chat_coverage(self) -> None:
        op = {"op": "cost_recompute.run", "period": "2026-11"}
        self.assertEqual(self.apply([op], "c-recompute-1")[0], 0)
        self.assertEqual(self.apply([op], "c-recompute-2")[0], 0)

        self.assertIn("list_cost_recompute_runs", [item["name"] for item in chat_tools.DECLARATIONS])
        self.assertEqual(permissions.tool_action("list_cost_recompute_runs"), "usage.summary.read")
        self.assertEqual(permissions.tool_action("propose_cost_recompute_run"), "price.write")
        self.assertEqual(permissions.action_for_op("cost_recompute.run"), "price.write")
        self.assertEqual(permissions.classify_route("GET", "/api/costs/recompute-runs"), ("action", "usage.summary.read"))
        self.assertIn("cost_recompute.run", main.SENSITIVE_CHANGE_OPS)
        self.assertIn("cost_recompute_run", permissions.WRITE_KIND_ACTIONS)
        fields = [f["name"] for f in chat_write.form_spec("cost_recompute_run", {})["fields"]]
        self.assertEqual(fields, ["period", "note"])
        self.assertEqual(chat_write.validate_values("cost_recompute_run", {"period": "2026-11", "note": "重算"}), [])
        self.assertNotEqual(chat_write.validate_values("cost_recompute_run", {"period": "bad"}), [])

        ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root",
               "kind": "internal", "session_id": "sess-1", "must_change_password": False}

        async def run():
            with mock.patch.object(main, "ADMIN_DB", str(self.admin)), \
                 mock.patch.object(main, "REGISTRY_DB", str(self.registry)), \
                 mock.patch.object(main, "USAGE_DB", str(self.usage)), \
                 mock.patch.object(main, "_session", side_effect=lambda request: ctx), \
                 mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"):
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    periods = await client.get("/api/costs/periods")
                    self.assertEqual(periods.status_code, 200, periods.text)
                    body = periods.json()
                    self.assertTrue(body["current_period"])
                    row = body["periods"][0]
                    self.assertEqual(row["period"], "2026-11")
                    self.assertEqual(row["period_start"], "2026-10-31T16:00:00Z")
                    self.assertEqual(row["period_end"], "2026-11-30T16:00:00Z")
                    self.assertEqual(row["timezone_offset_minutes"], 480)
                    self.assertEqual(row["api_cost"]["latest_version"], 2)
                    runs = await client.get("/api/costs/recompute-runs?period=2026-11")
                    self.assertEqual(runs.status_code, 200, runs.text)
                    payload = runs.json()
                    self.assertEqual(payload["period"], "2026-11")
                    self.assertEqual(payload["latest"]["version"], 2)
                    self.assertEqual([item["version"] for item in payload["runs"]], [2, 1])
                    missing = await client.get("/api/costs/recompute-runs")
                    self.assertEqual(missing.status_code, 422)
                    invalid = await client.get("/api/costs/recompute-runs?period=bad")
                    self.assertEqual(invalid.status_code, 422)
                    bad_limit = await client.get("/api/costs/recompute-runs?period=2026-11&limit=0")
                    self.assertEqual(bad_limit.status_code, 422)

        asyncio.run(run())

        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), \
             mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            tool = chat_tools.dispatch("list_cost_recompute_runs", {"period": "2026-11"}, role="platform_admin")
            self.assertTrue(tool["ok"])
            self.assertEqual(tool["runs"][0]["version"], 2)
            proposed = chat_write.propose("cost_recompute_run", {"period": "2026-11"})
            self.assertTrue(proposed["ok"])
        blocks, diag = chat_a2ui.blocks_for_tool(
            "list_cost_recompute_runs",
            {"ok": True, "period": "2026-11", "status": "open",
             "runs": [{"version": 2, "created_at": "2026-12-21T00:00:00Z", "actor": "admin",
                       "reason": "重算", "tokens": 2650, "unpriced_ratio": 0.0566,
                       "amounts": {"USD": 4280}}]},
            "p",
        )
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(blocks[0]["rows"][0][0], "v2")


if __name__ == "__main__":
    unittest.main()
