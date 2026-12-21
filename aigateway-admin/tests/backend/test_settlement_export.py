"""V1.1 阶段 4：组织级结算单（M5.6）与导出（M5.7）后端单测。"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import main
from server import settlement
from server.auth import permissions
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import SCHEMA_VERSION, AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.pricing import service as pricing
from server.subscriptions import service as subscription_service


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
        ("e1", "2026-11-15T02:00:00Z", "o1", "p1", "deepseek", "m-shared", "ep-anth", 200, 1000, 200, 500, "captured"),
        ("e2", "2026-11-16T02:00:00Z", "o1", "p1", "deepseek", "m-shared", "ep-oai", 200, 1000, 200, 400, "captured"),
        ("e3", "2026-11-18T02:00:00Z", "o2", "p2", "deepseek", "m-unknown", "", 200, 100, 50, 0, "captured"),
        ("e4", "2026-11-19T02:00:00Z", "o1", "p1", "deepseek", "m-shared", "ep-anth", 200, 40, 60, None, "not_captured"),
        ("e5", "2026-11-30T15:59:59Z", "o1", "p1", "deepseek", "m-shared", "ep-anth", 200, 100, 0, 0, "captured"),
        ("e6", "2026-11-30T16:00:00Z", "o2", "p2", "deepseek", "m-shared", "ep-anth", 200, 999, 0, 0, "captured"),
    ]
    for rid, ts, org, project, provider, model, endpoint, status, ti, to, cached, state in rows:
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, tenant_id, org_id, org_kind, project_id, application_id,"
            " tool_id, virtual_key_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,"
            " cached_tokens, usage_state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, ts, "t1", org, "internal", project, "", "", "", provider, model, endpoint, status, ti, to, cached, state),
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


class SettlementExportTests(unittest.TestCase):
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
        self.account, invite = AuthStore(self.admin).create_account(
            "exporter", "internal", "Exporter", created_by="bootstrap"
        )
        AuthStore(self.admin).accept_invite(invite["token"], "exporter long password 1")
        self.auth_store = AuthStore(self.admin)
        self.permission_store = PermissionStore(self.admin)
        self.permission_store.set_role(self.account["id"], "platform_admin", "test")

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

    def plan(self, ops, change_id="c-settle-plan"):
        return pricing.plan_price_change(list(ops), change_id, str(self.admin), str(self.registry), str(self.usage))

    def apply(self, ops, change_id="c-settle-1", actor="admin", reason="结算测试"):
        doc = {"change_id": change_id, "actor": actor, "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry), str(self.usage))

    def prepare_locked_period(self) -> None:
        self.assertEqual(self.apply([{"op": "cost_recompute.run", "period": "2026-11"}], "c-recompute")[0], 0)
        doc = {
            "change_id": "c-lock-1", "actor": "admin", "source_ip": "127.0.0.1",
            "reason": "锁账", "ops": [{"op": "cost_period.lock", "period": "2026-11"}],
        }
        code, report, detail = subscription_service.apply_change(
            doc, str(self.admin), str(self.registry), str(self.usage)
        )
        self.assertEqual(code, 0, detail or report)

    def insert_adjustment(self, adj_id: str, target: dict, amount: int, currency: str) -> None:
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO cost_adjustments (id, period, target_json, amount_micros, currency, reason,"
            " created_at, created_by, change_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (adj_id, "2026-11", json.dumps(target, ensure_ascii=False), amount, currency, "调整", "2026-12-20T00:00:00Z", "admin", "seed"),
        )
        conn.commit()
        conn.close()

    def test_schema_v10_tables_and_lazy_signing_key(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 10)
        conn = sqlite3.connect(self.admin)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"settlement_statements", "export_runs", "export_signing_keys"}.issubset(tables))
        first = settlement.ensure_signing_key(conn)
        second = settlement.ensure_signing_key(conn)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)
        conn.close()
        conn = sqlite3.connect(self.admin)
        for table in ("settlement_statements", "export_runs", "export_signing_keys"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("PRAGMA user_version=9")
        conn.commit()
        conn.close()
        AuthStore(self.admin).initialize()
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.admin)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"settlement_statements", "export_runs", "export_signing_keys"}.issubset(tables))
        conn.close()

    def test_statement_generation_versions_unpriced_and_adjustments(self) -> None:
        self.prepare_locked_period()
        self.insert_adjustment("adj-org", {"org_id": "o1"}, -100, "CNY")
        self.insert_adjustment("adj-project", {"project_id": "p1"}, 50, "CNY")
        self.insert_adjustment("adj-model", {"model": "m-shared"}, 25, "CNY")
        self.insert_adjustment("adj-other", {"org_id": "o2"}, 999, "CNY")
        self.insert_adjustment("adj-key", {"virtual_key_id": "k1"}, 10, "CNY")

        op = {"op": "settlement.generate", "period": "2026-11", "org_id": "o1", "note": "客户对账"}
        code, report, detail = self.plan([op], "c-statement-plan")
        self.assertEqual(code, 0, detail or report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["reload_required"], False)
        change = report["changes"][0]
        self.assertEqual(change["op"], "settlement.generate")
        self.assertEqual(change["after"]["version"], 1)
        self.assertEqual(change["after"]["totals"]["by_currency"]["USD"]["api_amount_micros"], 2680)
        conn = sqlite3.connect(self.admin)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM settlement_statements").fetchone()[0], 0)
        conn.close()

        code, report, detail = self.apply([op], "c-statement-1", reason="首次结算")
        self.assertEqual(code, 0, detail or report)
        listing = settlement.list_statements(str(self.admin), str(self.registry), period="2026-11", org_id="o1")
        self.assertEqual(len(listing["statements"]), 1)
        st = settlement.get_statement(str(self.admin), listing["statements"][0]["id"])
        self.assertEqual(st["version"], 1)
        self.assertEqual(st["org_id"], "o1")
        self.assertEqual(st["note"], "客户对账")
        self.assertEqual(st["source_recompute_version"], 1)
        self.assertIsNotNone(st["source_allocation_run_id"])
        snapshot = st["snapshot"]
        # API 行只含 o1，按模型 / 接入点展开且带量价参考单价
        api_lines = snapshot["api"]["lines"]
        self.assertTrue(api_lines and all(line["org_id"] == "o1" for line in api_lines))
        anth = next(line for line in api_lines if line["endpoint_id"] == "ep-anth" and line["priced"])
        self.assertEqual(anth["cost_micros"], 1600)
        self.assertEqual(anth["tokens_in"], 1100)
        self.assertEqual(anth["implied_unit_price_micros"], round(1600 * 1_000_000 / 1300))
        # 未计价占比说明
        unpriced = snapshot["api"]["unpriced"]
        self.assertEqual(unpriced["events"], 1)
        self.assertEqual(unpriced["tokens"], 100)
        self.assertAlmostEqual(unpriced["ratio"], 100 / 2600, places=5)
        self.assertEqual(unpriced["by_reason"].get("missing_tokens"), 1)
        self.assertIn("未计价", snapshot["api"]["unpriced_note"])
        # 调整项匹配：org / project / model 命中，其他组织与无法判定的密钥调整不纳入
        adj_ids = {item["id"] for item in snapshot["adjustments"]}
        self.assertEqual(adj_ids, {"adj-org", "adj-project", "adj-model"})
        self.assertEqual(snapshot["unmatched_adjustments"], 1)
        totals = snapshot["totals"]["by_currency"]
        self.assertEqual(totals["USD"]["api_amount_micros"], 2680)
        self.assertEqual(totals["CNY"]["adjustment_amount_micros"], -25)
        self.assertEqual(totals["CNY"]["total_micros"], -25)
        self.assertEqual(totals["USD"]["total_micros"], 2680)
        self.assertEqual(len(st["sha256"]), 64)

        code, report, detail = self.apply([op], "c-statement-2", reason="再次结算")
        self.assertEqual(code, 0, detail or report)
        self.assertEqual(report["changes"][0]["after"]["version"], 2)
        versions = [row["version"] for row in settlement.list_statements(
            str(self.admin), str(self.registry), period="2026-11", org_id="o1"
        )["statements"]]
        self.assertEqual(versions, [2, 1])

    def test_statement_rejects_open_period_and_missing_recompute(self) -> None:
        op = {"op": "settlement.generate", "period": "2026-11", "org_id": "o1"}
        code, report, detail = self.plan([op])
        self.assertEqual(code, 2)
        self.assertIn("锁定", "；".join(report["errors"]))
        # 直接锁账期但不生成重算快照
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO billing_periods (period, day_offset_minutes, status, locked_at, locked_by, note, created_at, updated_at)"
            " VALUES ('2026-11', 480, 'locked', '2026-12-01T00:00:00Z', 'admin', '', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()
        code, report, detail = self.plan([op])
        self.assertEqual(code, 2)
        self.assertIn("重算", "；".join(report["errors"]))

    def test_statement_subscription_section_from_locked_snapshot(self) -> None:
        self.prepare_locked_period()
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "INSERT INTO cost_allocation_runs (period, status, rule_version, summary_json, created_at, created_by, locked_at)"
            " VALUES ('2026-11', 'locked', 'v1', ?, '2026-12-02T00:00:00Z', 'admin', '2026-12-02T00:00:00Z')",
            (json.dumps({"currency_totals": [], "unrated": [{"reason": "model_not_covered", "event_count": 1, "tokens_in": 10, "tokens_out": 10}]}),),
        )
        run_id = cur.lastrowid
        rows = [
            (run_id, "2026-11", "bill-1", "h-1", "deepseek", "CNY", "o1", "p1", "", "", "", "m-shared",
             300, "credits", 300, 700, 300, 1000, 3, 600000, 600000, 0, None, "[]"),
            (run_id, "2026-11", "bill-1", "h-1", "deepseek", "CNY", "", "", "", "", "", "", 0, "credits", None,
             0, 0, 0, 0, 400000, None, 1, "no_usage_weight", "[]"),
        ]
        conn.executemany(
            "INSERT INTO cost_allocation_lines (run_id, period, bill_id, holding_id, provider_id, currency,"
            " org_id, project_id, application_id, tool_id, virtual_key_id, model, weight_value, weight_basis,"
            " credits_consumed, tokens_in, tokens_out, tokens_total, event_count, amount_micros,"
            " reference_unit_price_micros, unallocated, unallocated_reason, trace_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.execute(
            "INSERT INTO subscription_cost_bills (id, period, holding_id, provider_id, provider_account_ref,"
            " currency, amount_micros, source, invoice_ref, note, created_at, created_by, change_id, updated_at)"
            " VALUES ('bill-1', '2026-11', 'h-1', 'deepseek', '', 'CNY', 1000000, 'manual', 'INV-1', '',"
            " '2026-12-01T00:00:00Z', 'admin', 'seed', '2026-12-01T00:00:00Z')"
        )
        conn.execute("DELETE FROM subscription_usage_daily WHERE period_day LIKE '2026-11-%' AND org_id = 'o1'")
        conn.execute(
            "INSERT INTO subscription_usage_daily (period_day, holding_id, plan_id, plan_version, provider_id,"
            " org_id, project_id, application_id, tool_id, virtual_key_id, model, event_count, tokens_in, tokens_out,"
            " cached_tokens, weight_value, weight_basis, rating_status, unrated_reason)"
            " VALUES ('2026-11-15', 'h-1', 'plan-1', 1, 'deepseek', 'o1', 'p1', '', '', '', 'm-shared',"
            " 3, 700, 300, 0, 300, 'credits', 'rated', NULL),"
            " ('2026-11-16', 'h-1', 'plan-1', 1, 'deepseek', 'o1', 'p1', '', '', '', 'm-other',"
            " 1, 10, 10, 0, 0, 'credits', 'unrated', 'model_not_covered')"
        )
        conn.commit()
        conn.close()
        op = {"op": "settlement.generate", "period": "2026-11", "org_id": "o1"}
        code, report, detail = self.apply([op], "c-statement-sub")
        self.assertEqual(code, 0, detail or report)
        st = settlement.list_statements(str(self.admin), str(self.registry), period="2026-11", org_id="o1")["statements"][0]
        snapshot = settlement.get_statement(str(self.admin), st["id"])["snapshot"]
        sub = snapshot["subscription"]
        self.assertEqual(len(sub["lines"]), 1)
        self.assertEqual(sub["lines"][0]["amount_micros"], 600000)
        self.assertEqual(sub["lines"][0]["reference_unit_price_micros"], 600000)
        self.assertEqual(len(sub["unallocated_lines"]), 1)
        self.assertEqual(sub["unallocated_lines"][0]["unallocated_reason"], "no_usage_weight")
        self.assertTrue(sub["bills"] and sub["bills"][0]["id"] == "bill-1" and sub["bills"][0]["amount_micros"] == 1000000)
        self.assertEqual(sub["unrated"]["events"], 1)
        self.assertEqual(sub["unrated"]["ratio"], 0.25)
        self.assertEqual(sub["unrated"]["by_reason"].get("model_not_covered"), 1)
        self.assertEqual(snapshot["totals"]["by_currency"]["CNY"]["subscription_amount_micros"], 600000)

    def test_exports_reauth_routes_csv_parquet_and_scope(self) -> None:
        self.prepare_locked_period()
        op = {"op": "settlement.generate", "period": "2026-11", "org_id": "o1"}
        self.assertEqual(self.apply([op], "c-st-o1")[0], 0)
        self.assertEqual(self.apply(
            [{"op": "settlement.generate", "period": "2026-11", "org_id": "o2"}], "c-st-o2"
        )[0], 0)
        statements = settlement.list_statements(str(self.admin), str(self.registry), period="2026-11")["statements"]
        st_o1 = next(row for row in statements if row["org_id"] == "o1")
        st_o2 = next(row for row in statements if row["org_id"] == "o2")
        ctx = {
            "account_id": self.account["id"], "login_name": "exporter", "display_name": "Exporter",
            "kind": "internal", "session_id": "sess-export-1", "must_change_password": False,
        }
        password = "exporter long password 1"

        async def issue_and_export(client, body, password_value=password):
            re = await client.post("/api/auth/reauth-export", json={"password": password_value, **body})
            if re.status_code != 200:
                return re, None
            token = re.json()["reauth_token"]
            res = await client.post("/api/exports", json=body, headers={"X-Reauth-Token": token})
            return re, res

        async def run():
            with mock.patch.object(main, "ADMIN_DB", str(self.admin)), \
                 mock.patch.object(main, "REGISTRY_DB", str(self.registry)), \
                 mock.patch.object(main, "USAGE_DB", str(self.usage)), \
                 mock.patch.object(auth_context, "_AUTH_STORE", self.auth_store), \
                 mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True), \
                 mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False), \
                 mock.patch.object(auth_context, "_PERMISSION_STORE", self.permission_store), \
                 mock.patch.object(main, "_session", side_effect=lambda request: ctx), \
                 mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"):
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    body = {"kind": "usage_events", "format": "csv", "period": "2026-11", "reason": "对账导出"}
                    # 缺二次验证
                    res = await client.post("/api/exports", json=body)
                    self.assertEqual(res.status_code, 403)
                    self.assertEqual(res.json()["error"], "reauth_required")
                    # 错密码
                    bad, none = await issue_and_export(client, body, "wrong password")
                    self.assertEqual(bad.status_code, 401)
                    # 成功导出用量事件 CSV（账期内 5 行）
                    re_res, res = await issue_and_export(client, body)
                    self.assertEqual(re_res.status_code, 200)
                    self.assertEqual(res.status_code, 200, res.text)
                    self.assertEqual(res.headers["content-type"].split(";")[0], "text/csv")
                    self.assertEqual(res.headers["x-export-rows"], "5")
                    self.assertEqual(res.headers["x-export-truncated"], "0")
                    rows = list(csv.DictReader(io.StringIO(res.content.decode("utf-8"))))
                    self.assertEqual(len(rows), 5)
                    self.assertEqual(rows[0]["request_id"], "e1")
                    self.assertEqual({row["request_id"] for row in rows}, {"e1", "e2", "e3", "e4", "e5"})
                    self.assertIn("X-Export-Sha256", res.headers)
                    self.assertEqual(len(res.headers["x-export-signature"]), 64)
                    # 同一再认证凭证重放被拒
                    token = re_res.json()["reauth_token"]
                    replay = await client.post("/api/exports", json=body, headers={"X-Reauth-Token": token})
                    self.assertEqual(replay.status_code, 403)
                    self.assertEqual(replay.json()["error"], "reauth_consumed")
                    # Parquet 导出
                    pq_body = {"kind": "usage_events", "format": "parquet", "period": "2026-11", "reason": "列式导出"}
                    _, pq = await issue_and_export(client, pq_body)
                    self.assertEqual(pq.status_code, 200, pq.text)
                    self.assertTrue(pq.content.startswith(b"PAR1"))
                    self.assertTrue(pq.content.endswith(b"PAR1"))
                    self.assertEqual(pq.headers["x-export-rows"], "5")
                    # 成本聚合行导出
                    cost_body = {"kind": "cost_lines", "format": "csv", "period": "2026-11", "org_id": "o1"}
                    _, cost = await issue_and_export(client, cost_body)
                    self.assertEqual(cost.status_code, 200, cost.text)
                    cost_rows = list(csv.DictReader(io.StringIO(cost.content.decode("utf-8"))))
                    self.assertTrue(cost_rows and all(row["org_id"] == "o1" for row in cost_rows))
                    self.assertTrue(any(row["endpoint_id"] == "ep-anth" and row["cost_micros"] == "1600" for row in cost_rows))
                    # 缺重算快照的账期 409
                    missing_body = {"kind": "cost_lines", "format": "csv", "period": "2026-10"}
                    _, missing = await issue_and_export(client, missing_body)
                    self.assertEqual(missing.status_code, 409)
                    self.assertEqual(missing.json()["error"], "recompute_run_missing")
                    # 结算单 CSV / PDF 下载
                    csv_body = {"kind": "settlement_statement", "format": "csv", "statement_id": st_o1["id"]}
                    _, st_csv = await issue_and_export(client, csv_body)
                    self.assertEqual(st_csv.status_code, 200, st_csv.text)
                    text = st_csv.content.decode("utf-8")
                    self.assertIn("o1", text)
                    self.assertIn("2680", text)
                    pdf_body = {"kind": "settlement_statement", "format": "pdf", "statement_id": st_o1["id"]}
                    _, st_pdf = await issue_and_export(client, pdf_body)
                    self.assertEqual(st_pdf.status_code, 200, st_pdf.text)
                    self.assertTrue(st_pdf.content.startswith(b"%PDF-1.4"))
                    self.assertEqual(st_pdf.headers["content-type"], "application/pdf")
                    # 留痕与列表
                    runs_res = await client.get("/api/exports/runs")
                    self.assertEqual(runs_res.status_code, 200, runs_res.text)
                    runs = runs_res.json()["runs"]
                    self.assertGreaterEqual(len(runs), 5)
                    self.assertEqual(runs[0]["kind"], "settlement_statement")
                    self.assertIn("signature", runs[0])
                    # 数据范围：绑定到 o1 的账号只能看 o1 结算单与导出
                    bound_scope = {
                        "unrestricted": False, "org_id": "o1", "org_ids": ["o1"], "projects": None,
                        "scope_kind": "org", "role": "org_admin",
                    }
                    with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=bound_scope), \
                         mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "org_admin"):
                        st_list = await client.get("/api/costs/statements?period=2026-11")
                        self.assertEqual(st_list.status_code, 200, st_list.text)
                        self.assertEqual([row["org_id"] for row in st_list.json()["statements"]], ["o1"])
                        cross = await client.get("/api/costs/statements/" + st_o2["id"])
                        self.assertEqual(cross.status_code, 403)
                        own = await client.get("/api/costs/statements/" + st_o1["id"])
                        self.assertEqual(own.status_code, 200)
                        # 指定别的组织导出被拒
                        other_body = {"kind": "cost_lines", "format": "csv", "period": "2026-11", "org_id": "o2"}
                        re_other = await client.post("/api/auth/reauth-export", json={"password": password, **other_body})
                        self.assertEqual(re_other.status_code, 200)
                        res_other = await client.post(
                            "/api/exports", json=other_body,
                            headers={"X-Reauth-Token": re_other.json()["reauth_token"]},
                        )
                        self.assertEqual(res_other.status_code, 403)
                        self.assertEqual(res_other.json()["error"], "scope_forbidden")
                    # 截断：上限 2 行
                    with mock.patch.object(settlement, "MAX_EXPORT_ROWS", 2):
                        _, trunc = await issue_and_export(client, body)
                        self.assertEqual(trunc.status_code, 200, trunc.text)
                        self.assertEqual(trunc.headers["x-export-rows"], "2")
                        self.assertEqual(trunc.headers["x-export-truncated"], "1")
                        trunc_rows = list(csv.DictReader(io.StringIO(trunc.content.decode("utf-8"))))
                        self.assertEqual(len(trunc_rows), 2)

        asyncio.run(run())

    def test_read_routes_and_chat_coverage(self) -> None:
        self.prepare_locked_period()
        self.assertEqual(self.apply([{"op": "settlement.generate", "period": "2026-11", "org_id": "o1"}], "c-st-chat")[0], 0)
        self.assertEqual(permissions.action_for_op("settlement.generate"), "price.write")
        self.assertEqual(permissions.classify_route("POST", "/api/auth/reauth-export"), ("self", None))
        self.assertEqual(permissions.classify_route("POST", "/api/exports"), ("action", "export.run"))
        self.assertEqual(permissions.classify_route("GET", "/api/exports/runs"), ("action", "export.run"))
        self.assertEqual(permissions.classify_route("GET", "/api/costs/statements"), ("action", "usage.summary.read"))
        self.assertEqual(permissions.classify_route("GET", "/api/costs/statements/st_x"), ("action", "usage.summary.read"))
        self.assertEqual(permissions.tool_action("list_settlement_statements"), "usage.summary.read")
        self.assertEqual(permissions.tool_action("list_export_runs"), "export.run")
        self.assertEqual(permissions.tool_action("propose_settlement_generate"), "price.write")
        self.assertIn("settlement.generate", main.SENSITIVE_CHANGE_OPS)
        self.assertIn("settlement_generate", permissions.WRITE_KIND_ACTIONS)
        fields = [f["name"] for f in chat_write.form_spec("settlement_generate", {})["fields"]]
        self.assertEqual(fields, ["period", "org_id", "note"])
        self.assertEqual(chat_write.validate_values("settlement_generate", {"period": "2026-11", "org_id": "o1"}), [])
        self.assertNotEqual(chat_write.validate_values("settlement_generate", {"period": "bad", "org_id": "o1"}), [])
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), \
             mock.patch.object(main, "REGISTRY_DB", str(self.registry)), \
             mock.patch.object(main, "USAGE_DB", str(self.usage)):
            tool = chat_tools.dispatch("list_settlement_statements", {"period": "2026-11", "org_id": "o1"}, role="platform_admin")
            self.assertTrue(tool["ok"])
            self.assertEqual(tool["statements"][0]["org_id"], "o1")
            exports = chat_tools.dispatch("list_export_runs", {}, role="platform_admin")
            self.assertTrue(exports["ok"])
            self.assertIn("runs", exports)
            proposed = chat_write.propose("settlement_generate", {"period": "2026-11", "org_id": "o1"})
            self.assertTrue(proposed["ok"])
        blocks, diag = chat_a2ui.blocks_for_tool(
            "list_settlement_statements",
            {"ok": True, "statements": [{
                "id": "st_1", "period": "2026-11", "org_id": "o1", "version": 1,
                "created_at": "2026-12-21T00:00:00Z", "actor": "admin",
                "totals": {"by_currency": {"USD": {"total_micros": 2680}}},
            }]},
            "p",
        )
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(blocks[0]["rows"][0][0], "o1")


if __name__ == "__main__":
    unittest.main()
