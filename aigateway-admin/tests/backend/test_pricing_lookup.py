"""V1.1 阶段 2：模型别名（M3.4）与接入点绑价（M2.7）后端单测。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import main
from server.auth import permissions
from server.auth.store import SCHEMA_VERSION, AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.pricing import lookup as pricing_lookup
from server.pricing import service as pricing
from server.pricing import simulate as sim
from server.system import catalog_governance as cg


def _registry(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL
        );
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL,
            native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL,
            model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL,
            model_version TEXT, context_window INTEGER, max_output_tokens INTEGER
        );
        INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);
        INSERT INTO providers VALUES ('openrouter', 'OpenRouter', 'OPENROUTER_API_KEY', 1);
        INSERT INTO endpoints VALUES
            ('ep-ds', 'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro',
             'https://api.deepseek.com', 'chat', 10, 1, NULL, 128000, 8192);
        INSERT INTO endpoints VALUES
            ('ep-or', 'openrouter', 'deepseek-v4-pro', 'openai_chat', 'deepseek/deepseek-v4-pro',
             'https://openrouter.ai/api/v1', 'chat', 5, 1, NULL, 128000, 8192);
        """
    )
    conn.commit()
    conn.close()


def _price_row(**overrides):
    row = {
        "id": "p-basic", "version": 1, "provider_id": "deepseek", "model": "deepseek-v4-pro",
        "native_format": "anthropic_messages", "currency": "USD",
        "input_price_micros": 300000, "output_price_micros": 1200000,
        "cache_read_price_micros": 6000, "cache_write_price_micros": 15000,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "note": "基础价", "created_at": "2026-01-01T00:00:00Z", "change_id": "seed",
    }
    row.update(overrides)
    return row


class LookupTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.registry = root / "reg.db"
        self.admin = root / "admin.db"
        self.usage = root / "usage.db"
        _registry(self.registry)
        AuthStore(self.admin).initialize()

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

    def apply(self, ops, change_id: str = "c_lookup_1", reason: str = "别名与绑价测试"):
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry))

    def plan(self, ops, change_id: str = "c_lookup_plan"):
        return pricing.plan_price_change(list(ops), change_id, str(self.admin), str(self.registry))

    def lookup(self, ts_unix: int | None = None):
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            return pricing_lookup.PriceLookup(conn, ts_unix if ts_unix is not None else 1797811200)
        finally:
            conn.close()


class SchemaAndLookupTests(LookupTestBase):
    def test_schema_v8_tables_and_idempotent_migration(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 12)
        conn = sqlite3.connect(self.admin)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 12)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("model_aliases", tables)
        self.assertIn("endpoint_price_bindings", tables)
        conn.execute("DROP TABLE model_aliases")
        conn.execute("DROP TABLE endpoint_price_bindings")
        conn.execute("PRAGMA user_version=7")
        conn.commit()
        conn.close()
        AuthStore(self.admin).initialize()
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.admin)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 12)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("model_aliases", tables)
            self.assertIn("endpoint_price_bindings", tables)
        finally:
            conn.close()

    def test_private_helpers_not_required_and_empty_lookup_when_tables_absent(self) -> None:
        conn = sqlite3.connect(self.admin)
        conn.execute("DROP TABLE model_aliases")
        conn.execute("DROP TABLE endpoint_price_bindings")
        conn.commit()
        conn.close()
        self.insert_price(id="p1", model="m1")
        result = pricing_lookup.PriceLookup.load(str(self.admin), 1797811200).resolve(
            "m1", provider_id="deepseek", native_format="anthropic_messages"
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "p1")

    def test_lookup_alias_price_model_and_disabled_and_one_hop(self) -> None:
        self.insert_price(id="p-actual", model="deepseek-v4.1-flash")
        self.insert_price(id="p-price", model="deepseek-flash")
        code, report, detail = self.apply([
            {"op": "model_alias.upsert", "alias": "old-flash", "actual_model": "DeepSeek-V4.1-Flash-1214",
             "price_model": "deepseek-flash", "enabled": True, "note": "旧名按 Flash 计"},
            {"op": "model_alias.upsert", "alias": "disabled-name", "actual_model": "deepseek-flash",
             "enabled": False},
        ])
        self.assertEqual(code, 0, detail)
        assert report is not None and report["ok"]
        lk = self.lookup()
        price, match = lk.resolve_with_trace(
            "old-flash", provider_id="deepseek", native_format="anthropic_messages"
        )
        self.assertIsNotNone(price)
        self.assertEqual(price["id"], "p-price")
        self.assertEqual(match["criterion"], "provider_model_format")
        self.assertTrue(match["alias_applied"])
        self.assertEqual(match["actual_model"], "DeepSeek-V4.1-Flash-1214")
        self.assertEqual(match["price_model"], "deepseek-flash")
        # 停用别名不生效
        price2, match2 = lk.resolve_with_trace("disabled-name")
        self.assertIsNone(price2)
        self.assertEqual(match2["criterion"], "unpriced")
        self.assertFalse(match2["alias_applied"])
        # 别名只做一跳：a→b、b→c，只给 c 定价时 a 不能解析到 c
        code, _, detail = self.apply([
            {"op": "model_alias.upsert", "alias": "b-name", "actual_model": "c-name"},
            {"op": "model_alias.upsert", "alias": "a-name", "actual_model": "b-name"},
        ], change_id="c-hop")
        self.assertEqual(code, 0, detail)
        self.insert_price(id="p-c", model="c-name")
        price3, match3 = self.lookup().resolve_with_trace("a-name")
        self.assertIsNone(price3)
        self.assertEqual(match3["actual_model"], "b-name")
        self.assertTrue(match3["alias_applied"])  # 命中第一跳别名，但没有继续递归到 c-name

    def test_lookup_specificity_order_and_binding_priority_and_fallback(self) -> None:
        self.insert_price(id="p-generic", provider_id="", model="deepseek-v4-pro", native_format="")
        self.insert_price(id="p-provider", provider_id="deepseek", model="deepseek-v4-pro", native_format="")
        self.insert_price(id="p-format", provider_id="", model="deepseek-v4-pro", native_format="anthropic_messages")
        self.insert_price(id="p-both", provider_id="deepseek", model="deepseek-v4-pro", native_format="anthropic_messages")
        self.insert_price(
            id="p-bound", provider_id="deepseek", model="bound-model", native_format="openai_chat",
            input_price_micros=999999,
        )
        self.insert_price(
            id="p-future", provider_id="deepseek", model="deepseek-v4-pro", native_format="anthropic_messages",
            effective_from="2027-06-01T00:00:00Z",
        )
        lk = self.lookup(ts_unix=1797811200)  # 2026-12-21
        _, m = lk.resolve_with_trace("deepseek-v4-pro", provider_id="deepseek", native_format="anthropic_messages")
        self.assertEqual(m["criterion"], "provider_model_format")
        p_match = lk.resolve("deepseek-v4-pro", provider_id="deepseek", native_format="openai_chat")
        self.assertEqual(p_match["id"], "p-provider")
        proto = lk.resolve("deepseek-v4-pro", provider_id="openrouter", native_format="anthropic_messages")
        self.assertEqual(proto["id"], "p-format")
        generic = lk.resolve("deepseek-v4-pro", provider_id="openrouter", native_format="openai_responses")
        self.assertEqual(generic["id"], "p-generic")
        providers_only = lk.resolve("deepseek-v4-pro", provider_id="deepseek", native_format="openai_responses")
        self.assertEqual(providers_only["id"], "p-provider")

        code, _, detail = self.apply([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-bound"},
        ], change_id="c-bind-1")
        self.assertEqual(code, 0, detail)
        bound, bmatch = self.lookup(ts_unix=1797811200).resolve_with_trace(
            "deepseek-v4-pro", provider_id="deepseek", native_format="anthropic_messages", endpoint_id="ep-ds"
        )
        self.assertEqual(bound["id"], "p-bound")
        self.assertEqual(bmatch["criterion"], "endpoint_binding")
        self.assertEqual(bmatch["bound_price_id"], "p-bound")
        # 绑定价条目在事件时间未生效 → 回退标准匹配并记录原因
        code, _, detail = self.apply([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-future"},
        ], change_id="c-bind-2")
        self.assertEqual(code, 0, detail)
        fallback, fmatch = self.lookup(ts_unix=1797811200).resolve_with_trace(
            "deepseek-v4-pro", provider_id="deepseek", native_format="anthropic_messages", endpoint_id="ep-ds"
        )
        self.assertEqual(fallback["id"], "p-both")
        self.assertEqual(fmatch["criterion"], "provider_model_format")
        self.assertEqual(fmatch["binding_miss"], "not_effective_at_ts")
        future, _ = self.lookup(ts_unix=1811808000).resolve_with_trace(
            "deepseek-v4-pro", provider_id="deepseek", native_format="anthropic_messages", endpoint_id="ep-ds"
        )
        self.assertEqual(future["id"], "p-future")

    def test_effective_interval_left_closed_right_open(self) -> None:
        self.insert_price(
            id="p-v", version=1, model="deepseek-v4-pro", effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z", input_price_micros=100000,
        )
        self.insert_price(
            id="p-v", version=2, model="deepseek-v4-pro", effective_from="2026-06-01T00:00:00Z",
            effective_to=None, input_price_micros=200000,
        )
        before, _ = self.lookup(1780271999).resolve_with_trace(
            "deepseek-v4-pro", provider_id="deepseek", native_format="anthropic_messages"
        )
        at, _ = self.lookup(1780272000).resolve_with_trace(
            "deepseek-v4-pro", provider_id="deepseek", native_format="anthropic_messages"
        )
        self.assertEqual(before["version"], 1)
        self.assertEqual(at["version"], 2)

    def test_legacy_minimal_price_table_still_resolves(self) -> None:
        conn = sqlite3.connect(self.admin)
        conn.execute("DROP TABLE model_prices")
        conn.execute(
            "CREATE TABLE model_prices (id TEXT, version INTEGER, model TEXT, input_price_micros INTEGER, "
            "output_price_micros INTEGER, cache_read_price_micros INTEGER)"
        )
        conn.execute("INSERT INTO model_prices VALUES ('p1', 1, 'm-alpha', 1000000, 2000000, 500000)")
        conn.commit()
        conn.close()
        price = pricing_lookup.PriceLookup.load(str(self.admin), 1797811200).resolve("m-alpha")
        self.assertIsNotNone(price)
        self.assertEqual(price["id"], "p1")
        self.assertEqual(price["currency"], "USD")


class WriteOpsTests(LookupTestBase):
    def test_alias_upsert_update_disable_audit_and_validation(self) -> None:
        code, report, detail = self.apply([
            {"op": "model_alias.upsert", "alias": "old-flash", "actual_model": "new-flash",
             "price_model": "", "enabled": True, "note": "首次"},
        ], change_id="c-alias-0")
        self.assertEqual(code, 0, detail)
        assert report is not None and report["ok"]
        self.assertFalse(report["reload_required"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "model_alias.upsert")
        self.assertEqual(change["id"], "old-flash")
        self.assertIsNone(change["before"])
        self.assertEqual(change["after"]["actual_model"], "new-flash")
        self.assertEqual(change["after"]["price_model"], "")
        self.assertTrue(change["after"]["enabled"])

        code, report, detail = self.apply([
            {"op": "model_alias.upsert", "alias": "old-flash", "actual_model": "new-flash",
             "price_model": "flash-price", "enabled": False, "note": "停用改映射"},
        ], change_id="c-alias-1")
        self.assertEqual(code, 0, detail)
        assert report is not None and report["ok"]
        changes = report["changes"][0]
        self.assertEqual(changes["before"]["actual_model"], "new-flash")
        self.assertEqual(changes["after"]["price_model"], "flash-price")
        self.assertFalse(changes["after"]["enabled"])
        rows = pricing.list_model_aliases(str(self.admin))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["alias"], "old-flash")
        self.assertEqual(rows[0]["price_model"], "flash-price")
        self.assertFalse(rows[0]["enabled"])
        self.assertEqual(rows[0]["change_id"], "c-alias-1")
        self.assertEqual(rows[0]["created_at"], rows[0]["updated_at"])

        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            before = dict(conn.execute("SELECT * FROM model_aliases WHERE alias='old-flash'").fetchone())
        finally:
            conn.close()
        code, _, detail = self.apply([
            {"op": "model_alias.upsert", "alias": "old-flash", "actual_model": "newer-flash",
             "price_model": "", "enabled": True},
        ], change_id="c-alias-2")
        self.assertEqual(code, 0, detail)
        rows = pricing.list_model_aliases(str(self.admin), alias_filter="old-flash")
        self.assertEqual(rows[0]["actual_model"], "newer-flash")
        self.assertEqual(rows[0]["created_at"], before["created_at"])
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            audit = dict(conn.execute("SELECT * FROM pricing_changes WHERE change_id='c-alias-2'").fetchone())
            self.assertEqual(audit["category"], "price")
            self.assertIn("model_alias.upsert", audit["ops_json"])
        finally:
            conn.close()

        # 重复 alias 同文档拒绝；非法字段
        code, report, _ = self.plan([
            {"op": "model_alias.upsert", "alias": "dup", "actual_model": "a"},
            {"op": "model_alias.upsert", "alias": "dup", "actual_model": "b"},
        ])
        self.assertEqual(code, 2)
        assert report is not None and any("只能写一次" in e for e in report["errors"])
        for bad in [
            {"op": "model_alias.upsert", "alias": "", "actual_model": "a"},
            {"op": "model_alias.upsert", "alias": "a", "actual_model": "x\ny"},
            {"op": "model_alias.upsert", "alias": "a", "actual_model": "a", "note": "x" * 257},
        ]:
            code, report, _ = self.plan([bad], "c-bad")
            self.assertEqual(code, 2)
            assert report is not None and report["errors"]
        with self.assertRaises(pricing.PriceDocumentError):
            pricing._eval_ops(
                sqlite3.connect(self.admin),
                [{"op": "model_alias.upsert", "alias": "a", "actual_model": "a", "enabled": "yes"}],
                "c-bad", str(self.registry), "plan",
            )
        code, report, _ = self.plan([
            {"op": "model_alias.upsert", "alias": "a", "actual_model": "x" * 129},
        ])
        self.assertEqual(code, 2)
        assert report is not None and report["errors"]

    def test_binding_upsert_remove_validation_and_list_enrichment(self) -> None:
        self.insert_price(id="p-ds", model="deepseek-v4-pro")
        code, report, detail = self.plan([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds", "note": "绑定"},
        ])
        self.assertEqual(code, 0, detail)
        assert report is not None and report["ok"]
        after = report["changes"][0]["after"]
        self.assertEqual(after["endpoint_id"], "ep-ds")
        self.assertEqual(after["price_id"], "p-ds")
        code, report, detail = self.apply([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds", "note": "绑定"},
        ], change_id="c-bind-1")
        self.assertEqual(code, 0, detail)
        assert report is not None and report["ok"]
        rows = pricing.list_endpoint_bindings(str(self.admin), str(self.registry))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["endpoint"]["model_name"], "deepseek-v4-pro")
        self.assertEqual(row["endpoint"]["provider_name"], "DeepSeek")
        self.assertFalse(row["stale"])
        self.assertEqual(row["price"]["model"], "deepseek-v4-pro")
        self.assertEqual(row["price"]["currency"], "USD")

        # 更新保留 created_at
        created = row["created_at"]
        code, _, detail = self.apply([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds", "note": "改备注"},
        ], change_id="c-bind-2")
        self.assertEqual(code, 0, detail)
        rows = pricing.list_endpoint_bindings(str(self.admin), str(self.registry))
        self.assertEqual(rows[0]["created_at"], created)
        self.assertEqual(rows[0]["change_id"], "c-bind-2")
        self.assertEqual(rows[0]["note"], "改备注")

        # 校验：接入点不存在、价格不存在、重复目标、未知 remove、未知字段
        code, report, _ = self.plan([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-missing", "price_id": "p-ds"},
        ])
        self.assertEqual(code, 2)
        assert report is not None and any("接入点不存在" in e for e in report["errors"])
        code, report, _ = self.plan([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-missing"},
        ])
        self.assertEqual(code, 2)
        assert report is not None and any("价格条目不存在" in e for e in report["errors"])
        code, report, _ = self.plan([
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds"},
            {"op": "endpoint_price_binding.remove", "endpoint_id": "ep-ds"},
        ])
        self.assertEqual(code, 2)
        assert report is not None and any("只能绑定或解除一次" in e for e in report["errors"])
        code, report, _ = self.plan([
            {"op": "endpoint_price_binding.remove", "endpoint_id": "ep-or"},
        ])
        self.assertEqual(code, 2)
        assert report is not None and any("绑定不存在" in e for e in report["errors"])
        with self.assertRaises(pricing.PriceDocumentError):
            pricing._eval_ops(
                sqlite3.connect(self.admin),
                [{"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds", "extra": 1}],
                "c-bad", str(self.registry), "plan",
            )

        # 解除绑定
        code, report, detail = self.apply([
            {"op": "endpoint_price_binding.remove", "endpoint_id": "ep-ds"},
        ], change_id="c-bind-3")
        self.assertEqual(code, 0, detail)
        assert report is not None and report["ok"]
        self.assertEqual(report["changes"][0]["before"]["price_id"], "p-ds")
        self.assertIsNone(report["changes"][0]["after"])
        self.assertEqual(pricing.list_endpoint_bindings(str(self.admin), str(self.registry)), [])

    def test_binding_can_reference_price_published_in_same_document(self) -> None:
        code, report, detail = self._plan_and_apply_mixed()
        self.assertEqual(code, 0, detail)
        assert report is not None and report["ok"]
        self.assertEqual(pricing.list_endpoint_bindings(str(self.admin), str(self.registry))[0]["price_id"], "p-new")
        self.assertEqual(pricing.list_prices(str(self.admin), str(self.registry))[0]["id"], "p-new")

    def _plan_and_apply_mixed(self):
        ops = [
            {"op": "price.publish", "id": "p-new", "provider_id": "deepseek", "model": "deepseek-v4-pro",
             "native_format": "anthropic_messages", "currency": "USD", "input_price_micros": 100000,
             "output_price_micros": 200000, "cache_read_price_micros": 1000,
             "effective_from": "2026-01-01T00:00:00Z"},
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-new"},
        ]
        code, report, detail = self.plan(ops, "c-mixed")
        if code != 0:
            return code, report, detail
        self.assertEqual(code, 0, detail)
        return self.apply(ops, change_id="c-mixed")

    def test_price_class_purity_permissions_and_sensitivity(self) -> None:
        self.assertTrue(pricing.has_price_ops([{"op": "model_alias.upsert"}]))
        self.assertTrue(pricing.is_price_only_ops([
            {"op": "model_alias.upsert"}, {"op": "endpoint_price_binding.upsert"},
        ]))
        self.assertFalse(pricing.is_price_only_ops([
            {"op": "model_alias.upsert"}, {"op": "provider.upsert"},
        ]))
        self.assertEqual(permissions.action_for_op("model_alias.upsert"), "model_catalog.write")
        self.assertEqual(permissions.action_for_op("endpoint_price_binding.upsert"), "price.write")
        self.assertEqual(permissions.action_for_op("endpoint_price_binding.remove"), "price.write")
        for op in ("model_alias.upsert", "endpoint_price_binding.upsert", "endpoint_price_binding.remove"):
            self.assertIn(op, main.SENSITIVE_CHANGE_OPS)
            self.assertEqual(main._sensitive_ops([{"op": op, "id": "x"}]), [op])
            self.assertEqual(permissions.classify_route("GET", "/api/pricing/aliases"), ("action", "config.read"))
            self.assertEqual(permissions.classify_route("GET", "/api/pricing/endpoint-bindings"), ("action", "config.read"))
        self.assertEqual(main._estimate_impact({"changes": [{"op": "model_alias.upsert", "id": "a"}]})["available"], True)
        self.assertEqual(main._estimate_impact({"changes": [{"op": "endpoint_price_binding.upsert", "id": "e"}]})["available"], True)


class SimulateAndCostTests(LookupTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.insert_price(id="p-ds", provider_id="deepseek", model="deepseek-v4-pro",
                          native_format="anthropic_messages")
        self.insert_price(id="p-flash", provider_id="deepseek", model="deepseek-flash",
                          native_format="anthropic_messages",
                          input_price_micros=100000, output_price_micros=200000, cache_read_price_micros=1000)
        self.insert_price(id="p-or", provider_id="openrouter", model="deepseek-v4-pro",
                          native_format="openai_chat", input_price_micros=900000)
        code, _, detail = self.apply([
            {"op": "model_alias.upsert", "alias": "old-flash", "actual_model": "DeepSeek-V4.1-Flash",
             "price_model": "deepseek-flash"},
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds"},
        ], change_id="c-seed")
        self.assertEqual(code, 0, detail)

    def test_simulate_uses_alias_binding_and_reports_lookup(self) -> None:
        body = {
            "provider_id": "deepseek", "model": "old-flash",
            "native_format": "anthropic_messages", "ts": "2026-12-16T08:00:00Z",
            "usage": {"input_tokens": 1000000, "output_tokens": 0, "cache_read_tokens": 0},
        }
        result = sim.simulate(str(self.admin), str(self.registry), body)
        self.assertTrue(result["ok"])
        self.assertEqual(result["base_price"]["id"], "p-flash")
        self.assertEqual(result["lookup"]["criterion"], "provider_model_format")
        self.assertTrue(result["lookup"]["alias_applied"])
        self.assertEqual(result["lookup"]["price_model"], "deepseek-flash")
        bound = sim.simulate(str(self.admin), str(self.registry), {**body, "endpoint_id": "ep-ds"})
        self.assertEqual(bound["base_price"]["id"], "p-ds")
        self.assertEqual(bound["lookup"]["criterion"], "endpoint_binding")
        self.assertEqual(bound["lookup"]["bound_price_id"], "p-ds")
        explicit = sim.simulate(str(self.admin), str(self.registry), {**body, "base_price_id": "p-or"})
        self.assertEqual(explicit["base_price"]["id"], "p-or")
        self.assertEqual(explicit["lookup"]["criterion"], "explicit_base_price_id")
        self.assertEqual(explicit["lookup"]["alias_applied"], False)
        with self.assertRaises(sim.SimulateError) as ctx:
            sim.simulate(str(self.admin), str(self.registry), {**body, "endpoint_id": "Bad ID"})
        self.assertEqual(ctx.exception.status, 422)
        missing = sim.simulate(str(self.admin), str(self.registry), {**body, "model": "no-such"})
        self.assertEqual(missing["status"], "unpriced")
        self.assertEqual(missing["lookup"]["criterion"], "unpriced")

    def test_estimate_usage_cost_uses_endpoint_and_alias(self) -> None:
        bound = cg.estimate_usage_cost(
            str(self.admin), "old-flash", 1_000_000, 0, 0,
            endpoint_id="ep-ds", provider_id="deepseek", native_format="anthropic_messages",
            ts="2026-12-16T08:00:00Z",
        )
        self.assertEqual(bound, {"estimated_cost_micros": 300000, "currency": "USD"})
        alias = cg.estimate_usage_cost(
            str(self.admin), "old-flash", 1_000_000, 0, 0,
            provider_id="deepseek", native_format="anthropic_messages", ts="2026-12-16T08:00:00Z",
        )
        self.assertEqual(alias, {"estimated_cost_micros": 100000, "currency": "USD"})
        self.assertIsNone(cg.estimate_usage_cost(str(self.admin), "no-such", 1, 1, 0))

    def test_spend_and_unpriced_breakdown_use_lookup(self) -> None:
        day = "2026-12-21"
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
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
            INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
            """
        )
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (day, "org-a", "internal", "", "", "k1", "old-flash", "deepseek", "", 200,
             1, 0, 0, 1_000_000, 0, 0, 0, f"{day}T08:00:00Z"),
        )
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (day, "org-a", "internal", "", "", "k1", "deepseek-v4-pro", "deepseek", "ep-ds", 200,
             1, 0, 0, 1_000_000, 0, 0, 0, f"{day}T08:00:00Z"),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(cg.time, "time", return_value=1797811200):
            spend = cg.spend_breakdown(
                str(self.usage), str(self.admin), from_day=day, to_day=day,
                group_by="model", limit=10,
            )
            self.assertEqual(spend["totals"]["unpriced_tokens"], 0)
            rows = {row["id"]: row for row in spend["rows"]}
            self.assertEqual(rows["old-flash"]["spent_micros"], 100000)
            self.assertEqual(rows["deepseek-v4-pro"]["spent_micros"], 300000)
            self.assertEqual(spend["totals"]["spent_micros"], 400000)
            unpriced = cg.unpriced_breakdown(
                str(self.usage), str(self.admin), from_day=day, to_day=day, group_by="model",
            )
            self.assertEqual(unpriced["totals"]["by_reason"]["missing_price"], 0)
            self.assertEqual(unpriced["rows"], [])


class ChatAndApiTests(LookupTestBase):
    def test_chat_tools_forms_and_a2ui(self) -> None:
        self.insert_price(id="p-ds", model="deepseek-v4-pro")
        self.apply([
            {"op": "model_alias.upsert", "alias": "old", "actual_model": "new", "price_model": "deepseek-v4-pro"},
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds", "note": "绑定"},
        ], change_id="c-chat")
        names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertIn("list_model_aliases", names)
        self.assertIn("list_endpoint_price_bindings", names)
        self.assertEqual(permissions.tool_action("list_model_aliases"), "config.read")
        self.assertEqual(permissions.tool_action("list_endpoint_price_bindings"), "config.read")
        self.assertEqual(permissions.tool_action("propose_model_alias_upsert"), "model_catalog.write")
        self.assertEqual(permissions.tool_action("propose_endpoint_price_binding_upsert"), "price.write")
        self.assertEqual(permissions.tool_action("propose_endpoint_price_binding_remove"), "price.write")

        fields = [f["name"] for f in chat_write.form_spec("model_alias_upsert", {})["fields"]]
        self.assertEqual(fields, ["alias", "actual_model", "price_model", "enabled", "note"])
        self.assertEqual(chat_write.validate_values("model_alias_upsert", {
            "alias": "old", "actual_model": "new", "price_model": "", "enabled": "true", "note": "",
        }), [])
        self.assertNotEqual(chat_write.validate_values("model_alias_upsert", {"alias": "", "actual_model": "new"}), [])
        self.assertEqual(
            [f["name"] for f in chat_write.form_spec("endpoint_price_binding_upsert", {})["fields"]],
            ["endpoint_id", "price_id", "note"],
        )
        self.assertEqual(
            [f["name"] for f in chat_write.form_spec("endpoint_price_binding_remove", {})["fields"]],
            ["endpoint_id"],
        )
        self.assertEqual(chat_write.validate_values("endpoint_price_binding_upsert", {
            "endpoint_id": "ep-ds", "price_id": "p-ds", "note": "",
        }), [])
        self.assertNotEqual(chat_write.validate_values("endpoint_price_binding_upsert", {
            "endpoint_id": "Bad ID", "price_id": "p-ds",
        }), [])
        self.assertNotEqual(chat_write.validate_values("endpoint_price_binding_remove", {"endpoint_id": ""}), [])

        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), \
             mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            aliases = chat_tools.dispatch("list_model_aliases", {}, role="platform_admin")
            self.assertTrue(aliases["ok"])
            self.assertEqual(aliases["aliases"][0]["alias"], "old")
            bindings = chat_tools.dispatch("list_endpoint_price_bindings", {}, role="platform_admin")
            self.assertTrue(bindings["ok"])
            self.assertEqual(bindings["bindings"][0]["endpoint_id"], "ep-ds")
            proposed = chat_write.propose("model_alias_upsert", {"alias": "old"})
            self.assertTrue(proposed["ok"])
            self.assertEqual(proposed["prefill"]["actual_model"], "new")
            proposed_b = chat_write.propose("endpoint_price_binding_upsert", {"endpoint_id": "ep-ds"})
            self.assertTrue(proposed_b["ok"])
            self.assertEqual(proposed_b["prefill"]["price_id"], "p-ds")

        alias_blocks, diag = chat_a2ui.blocks_for_tool(
            "list_model_aliases",
            {"ok": True, "aliases": [{"alias": "old", "actual_model": "new", "price_model": "",
                                      "enabled": True, "note": "备注", "updated_at": "2026-12-21T00:00:00Z"}]},
            "p",
        )
        self.assertEqual(diag, [])
        self.assertEqual(alias_blocks[0]["component"], "Table")
        self.assertEqual(alias_blocks[0]["rows"][0][0], "old")
        binding_blocks, diag2 = chat_a2ui.blocks_for_tool(
            "list_endpoint_price_bindings",
            {"ok": True, "bindings": [{"endpoint_id": "ep-ds", "price_id": "p-ds", "note": "绑定",
                                       "endpoint": {"provider_name": "DeepSeek", "model_name": "deepseek-v4-pro",
                                                    "native_format": "anthropic_messages"},
                                       "price": {"model": "deepseek-v4-pro", "currency": "USD", "latest_version": 1}}]},
            "p",
        )
        self.assertEqual(diag2, [])
        self.assertEqual(binding_blocks[0]["rows"][0][0], "ep-ds")

    def test_read_routes_and_missing_table_degradation(self) -> None:
        import asyncio

        self.insert_price(id="p-ds", model="deepseek-v4-pro")
        self.plan([
            {"op": "model_alias.upsert", "alias": "old", "actual_model": "new"},
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds"},
        ])
        # plan 只预览不落库，改走 apply
        self.apply([
            {"op": "model_alias.upsert", "alias": "old", "actual_model": "new"},
            {"op": "endpoint_price_binding.upsert", "endpoint_id": "ep-ds", "price_id": "p-ds"},
        ], change_id="c-api")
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
                    aliases = await client.get("/api/pricing/aliases")
                    self.assertEqual(aliases.status_code, 200, aliases.text)
                    self.assertEqual(aliases.json()["aliases"][0]["alias"], "old")
                    filtered = await client.get("/api/pricing/aliases?alias=old")
                    self.assertEqual(len(filtered.json()["aliases"]), 1)
                    self.assertEqual((await client.get("/api/pricing/aliases?alias=none")).json()["aliases"], [])
                    bindings = await client.get("/api/pricing/endpoint-bindings")
                    self.assertEqual(bindings.status_code, 200, bindings.text)
                    body = bindings.json()
                    self.assertTrue(body["registry_available"])
                    self.assertEqual(body["bindings"][0]["endpoint"]["id"], "ep-ds")
                    self.assertEqual(body["bindings"][0]["price"]["latest_version"], 1)

        asyncio.run(run())
