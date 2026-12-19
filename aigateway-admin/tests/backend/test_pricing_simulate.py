"""V1.2 WP0：只读试算服务 POST /api/pricing/simulate 的单元测试。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from server.pricing import service as pricing
from server.pricing import simulate as sim
from server.auth.store import AuthStore
from server.auth.permissions import classify_route


PRICE_COLUMNS = (
    "id", "version", "provider_id", "model", "native_format", "currency",
    "input_price_micros", "output_price_micros", "cache_read_price_micros",
    "cache_write_price_micros", "effective_from", "effective_to", "note",
    "created_at", "change_id",
)


class SimulateTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self.tmp.name) / "reg.db"
        self.admin = Path(self.tmp.name) / "admin.db"
        conn = sqlite3.connect(self.registry)
        conn.execute("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)")
        conn.execute("INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1)")
        conn.commit()
        conn.close()
        AuthStore(self.admin).initialize()
        self.insert_price({
            "id": "ds-flash", "version": 1, "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "input_price_micros": 300000, "output_price_micros": 1200000,
            "cache_read_price_micros": 6000, "cache_write_price_micros": 15000,
            "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def insert_price(self, row):
        values = {
            "id": row["id"], "version": row["version"], "provider_id": row.get("provider_id", ""),
            "model": row["model"], "native_format": row.get("native_format", ""),
            "currency": row.get("currency", "USD"),
            "input_price_micros": row.get("input_price_micros", 300000),
            "output_price_micros": row.get("output_price_micros", 1200000),
            "cache_read_price_micros": row.get("cache_read_price_micros", 6000),
            "cache_write_price_micros": row.get("cache_write_price_micros"),
            "effective_from": row.get("effective_from", "2026-01-01T00:00:00Z"),
            "effective_to": row.get("effective_to"),
            "note": row.get("note"), "created_at": "2026-01-01T00:00:00Z",
            "change_id": row.get("change_id", "chg"),
        }
        conn = sqlite3.connect(self.admin)
        conn.execute(
            f"INSERT INTO model_prices ({', '.join(PRICE_COLUMNS)}) VALUES ({','.join('?' for _ in PRICE_COLUMNS)})",
            tuple(values[col] for col in PRICE_COLUMNS),
        )
        conn.commit()
        conn.close()

    def insert_rule(self, row):
        stored = row.get("rule_json")
        if not isinstance(stored, str):
            stored = json.dumps(stored, ensure_ascii=False)
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO price_rules (id, version, provider_id, model, native_format, currency,"
            " effective_from, effective_to, base_price_id, pricing_model_type, rule_json, note, created_at, change_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["id"], row["version"], row.get("provider_id", ""), row["model"],
                row.get("native_format", ""), row.get("currency", "USD"),
                row.get("effective_from", "2026-01-01T00:00:00Z"), row.get("effective_to"),
                row.get("base_price_id"), row.get("pricing_model_type", "rule_set"), stored,
                row.get("note"), "2026-01-01T00:00:00Z", row.get("change_id", "chg-rule"),
            ),
        )
        conn.commit()
        conn.close()

    def request(self, **overrides):
        body = {
            "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "ts": "2026-12-16T08:00:00Z",
            "usage": {"input_tokens": 1000, "output_tokens": 500, "cache_read_tokens": 200},
        }
        body.update(overrides)
        return sim.simulate(str(self.admin), str(self.registry), body)


class BasePriceSelectionTests(SimulateTestBase):
    def test_base_price_lines_total_tags_trace(self):
        result = self.request()
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["rule_source"], "none")
        self.assertIsNone(result["rule"])
        self.assertEqual(result["base_price"]["id"], "ds-flash")
        self.assertEqual(result["base_price"]["version"], 1)
        # 300 + 600 + 1.2→1 = 901
        self.assertEqual(result["total_micros"], 901)
        self.assertEqual([line["meter"] for line in result["lines"]], [
            "input_tokens", "output_tokens", "cache_read_tokens",
        ])
        self.assertIn("base_price:ds-flash@v1:input_tokens", result["price_tags"])
        self.assertEqual(result["trace"][-1]["step"], "result")

    def test_scope_specificity(self):
        self.insert_price({
            "id": "generic", "version": 1, "provider_id": "", "model": "deepseek-flash",
            "native_format": "", "input_price_micros": 999999,
            "output_price_micros": 999999, "cache_read_price_micros": 999999,
            "cache_write_price_micros": 999999, "effective_from": "2026-01-01T00:00:00Z",
        })
        exact = self.request()
        self.assertEqual(exact["base_price"]["id"], "ds-flash")
        generic = self.request(provider_id="", native_format="")
        self.assertEqual(generic["base_price"]["id"], "generic")
        self.assertEqual([line["amount_micros"] for line in generic["lines"]], [1000, 500, 200])
        self.assertEqual(generic["total_micros"], 1700)

    def test_ts_selects_active_version_and_base_price_id(self):
        self.insert_price({
            "id": "ds-flash", "version": 2, "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "input_price_micros": 600000, "output_price_micros": 1200000,
            "cache_read_price_micros": 6000, "cache_write_price_micros": 15000,
            "effective_from": "2027-01-01T00:00:00Z", "effective_to": None,
        })
        old = self.request(ts="2026-12-16T08:00:00Z")
        self.assertEqual(old["base_price"]["version"], 1)
        new = self.request(ts="2027-06-01T00:00:00Z")
        self.assertEqual(new["base_price"]["version"], 2)
        self.assertEqual(new["lines"][0]["amount_micros"], 600)
        self.insert_price({
            "id": "ds-alt", "version": 1, "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "input_price_micros": 1000, "output_price_micros": 1000,
            "cache_read_price_micros": 1000, "cache_write_price_micros": None,
            "effective_from": "2026-01-01T00:00:00Z",
        })
        alt = self.request(base_price_id="ds-alt")
        self.assertEqual(alt["base_price"]["id"], "ds-alt")
        self.assertEqual(alt["total_micros"], 2)  # 1 + 0.5→1 + 0.2→0

    def test_openai_usage_normalization_and_invalid_usage(self):
        self.insert_price({
            "id": "oa-generic", "version": 1, "provider_id": "", "model": "gpt-x",
            "native_format": "", "input_price_micros": 300000, "output_price_micros": 1200000,
            "cache_read_price_micros": 6000, "cache_write_price_micros": 15000,
            "effective_from": "2026-01-01T00:00:00Z",
        })
        openai = self.request(
            provider_id="openai", model="gpt-x", native_format="openai_chat",
            usage={"input_tokens": 1200, "output_tokens": 500, "cache_read_tokens": 200},
        )
        self.assertEqual(openai["meters"]["input_tokens"], 1000)
        self.assertEqual(openai["meters"]["cache_read_tokens"], 200)
        self.assertEqual(openai["total_micros"], 901)
        anthropic = self.request(usage={"input_tokens": 1000, "output_tokens": 500, "cache_read_tokens": 200})
        self.assertEqual(anthropic["total_micros"], openai["total_micros"])
        with self.assertRaises(sim.SimulateError) as ctx:
            self.request(
                provider_id="openai", model="gpt-x", native_format="openai_chat",
                usage={"input_tokens": 100, "cache_read_tokens": 200},
            )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "invalid_simulate_request")

    def test_missing_price_and_partial_missing_field_unpriced(self):
        missing = self.request(model="no-such-model")
        self.assertEqual(missing["status"], "unpriced")
        self.assertTrue(missing["ok"])
        self.assertIsNone(missing["total_micros"])
        self.assertIsNone(missing["total_credits"])
        self.assertIsNone(missing["base_price"])
        self.assertTrue(missing["unpriced_reasons"])
        self.insert_price({
            "id": "ds-nowrite", "version": 1, "provider_id": "deepseek", "model": "deepseek-nowrite",
            "native_format": "anthropic_messages", "currency": "USD",
            "input_price_micros": 300000, "output_price_micros": 1200000,
            "cache_read_price_micros": 6000, "cache_write_price_micros": None,
            "effective_from": "2026-01-01T00:00:00Z",
        })
        partial = self.request(
            model="deepseek-nowrite",
            usage={"input_tokens": 100, "cache_write_tokens": 50},
        )
        self.assertEqual(partial["status"], "unpriced")
        self.assertIsNone(partial["total_micros"])
        cache_line = [line for line in partial["lines"] if line["meter"] == "cache_write_tokens"][0]
        self.assertTrue(cache_line["unpriced"])
        self.assertIsNone(cache_line["amount_micros"])
        self.assertTrue(any("cache_write_price_micros" in reason for reason in partial["unpriced_reasons"]))
        # 指定了不存在生效版本的 base_price_id：未计价并给出原因
        gone = self.request(base_price_id="ds-missing")
        self.assertEqual(gone["status"], "unpriced")
        self.assertIsNone(gone["total_micros"])
        self.assertTrue(any("ds-missing" in reason for reason in gone["unpriced_reasons"]))


class InlineAndStoredRuleTests(SimulateTestBase):
    def _inline_rule(self):
        return {
            "pricing_model_type": "rule_set",
            "rule_json": {
                "include_base_price": True,
                "modifiers": [{
                    "id": "offpeak", "effect": "multiply", "params": {"numerator": 1, "denominator": 2},
                    "when": {"time_window": {"timezone": "Asia/Shanghai", "start": "22:00", "end": "06:00"}},
                }],
                "credits": [
                    {"id": "points", "primitive": "price_equivalent", "params": {"micros_per_credit": 10}},
                ],
            },
        }

    def test_inline_rule_credits_tags_trace(self):
        result = self.request(
            ts="2026-12-16T15:00:00Z",  # 上海 23:00，命中非峰时 1/2
            usage={"input_tokens": 1000},
            rule=self._inline_rule(),
        )
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["rule_source"], "inline")
        self.assertEqual(result["rule"]["pricing_model_type"], "rule_set")
        self.assertEqual(result["total_micros"], 150)
        self.assertEqual(result["total_credits"], 15)
        self.assertEqual(result["credits"][0]["id"], "points")
        self.assertIn("modifier:offpeak", result["price_tags"])
        self.assertIn("credit:points", result["price_tags"])
        steps = [entry.get("step") for entry in result["trace"]]
        self.assertIn("base_price", steps)
        self.assertIn("modifier", steps)
        self.assertIn("credit", steps)
        self.assertEqual(steps[-1], "result")

    def test_inline_bad_rule_or_cel_is_rejected(self):
        bad_rule = {"pricing_model_type": "rule_set", "rule_json": {
            "components": [{"meter": "input_tokens", "primitive": "unknown_prim", "params": {}}],
        }}
        with self.assertRaises(sim.SimulateError) as ctx:
            self.request(rule=bad_rule)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (422, "pricing_config_invalid"))
        bad_cel = {"pricing_model_type": "rule_set", "rule_json": {
            "components": [{"meter": "input_tokens", "primitive": "cel_expression", "params": {"expression": "1 +"}}],
        }}
        with self.assertRaises(sim.SimulateError) as ctx:
            self.request(rule=bad_cel)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (422, "pricing_config_invalid"))

    def test_ts_defaults_to_now(self):
        now = 1797400000.0
        result = sim.simulate(
            str(self.admin), str(self.registry),
            {"provider_id": "deepseek", "model": "deepseek-flash",
             "native_format": "anthropic_messages",
             "usage": {"input_tokens": 1000}},
            now=now,
        )
        self.assertEqual(result["event_time"], pricing.utc_now_iso(now))
        self.assertEqual(result["status"], "priced")

    def test_stored_rule_versions_scope_and_errors(self):
        base_rule = {"include_base_price": True, "modifiers": [{
            "id": "promo", "effect": "multiply", "params": {"factor": "0.5"},
        }]}
        self.insert_rule({
            "id": "glm-rule", "version": 1, "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "effective_from": "2026-01-01T00:00:00Z", "effective_to": "2027-01-01T00:00:00Z",
            "base_price_id": "ds-flash", "rule_json": base_rule,
        })
        self.insert_rule({
            "id": "glm-rule", "version": 2, "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "effective_from": "2027-01-01T00:00:00Z", "effective_to": None,
            "base_price_id": "ds-flash",
            "rule_json": {"include_base_price": True, "modifiers": [{
                "id": "promo2", "effect": "multiply", "params": {"factor": "0.75"},
            }]},
        })
        usage = {"input_tokens": 1000}
        v1 = self.request(rule_id="glm-rule", ts="2026-12-16T08:00:00Z", usage=usage)
        self.assertEqual(v1["rule"]["version"], 1)
        self.assertEqual(v1["total_micros"], 150)
        v2 = self.request(rule_id="glm-rule", ts="2027-06-01T00:00:00Z", usage=usage)
        self.assertEqual(v2["rule"]["version"], 2)
        self.assertEqual(v2["total_micros"], 225)
        pinned = self.request(rule_id="glm-rule", rule_version=1, ts="2027-06-01T00:00:00Z", usage=usage)
        self.assertEqual(pinned["rule"]["version"], 1)
        self.assertEqual(pinned["total_micros"], 150)
        self.assertEqual(v1["rule_source"], "stored")
        self.assertIsNone(v1["rule"].get("rule_json"))

        with self.assertRaises(sim.SimulateError) as ctx:
            self.request(rule_id="glm-rule", model="deepseek-other", usage=usage)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (422, "pricing_rule_scope_mismatch"))
        with self.assertRaises(sim.SimulateError) as ctx:
            self.request(rule_id="no-such-rule", usage=usage)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (422, "pricing_rule_not_found"))
        # 违反规则的 JSON 字符串失败关闭
        self.insert_rule({
            "id": "broken-rule", "version": 1, "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "base_price_id": "ds-flash", "rule_json": "{not-json",
        })
        with self.assertRaises(sim.SimulateError) as ctx:
            self.request(rule_id="broken-rule", usage=usage)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (422, "pricing_config_invalid"))
        # 规则币种与请求币种不一致
        with self.assertRaises(sim.SimulateError) as ctx:
            self.request(rule_id="glm-rule", ts="2026-12-16T08:00:00Z", usage=usage, currency="CNY")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (422, "pricing_currency_mismatch"))


class RequestValidationTests(SimulateTestBase):
    def _bad(self, body, code="invalid_simulate_request"):
        with self.assertRaises(sim.SimulateError) as ctx:
            sim.simulate(str(self.admin), str(self.registry), body)
        self.assertEqual(ctx.exception.status, 422, ctx.exception.detail)
        self.assertEqual(ctx.exception.code, code, ctx.exception.detail)
        return ctx.exception

    def test_request_validation_errors(self):
        good = {
            "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "ts": "2026-12-16T08:00:00Z",
            "usage": {"input_tokens": 1000},
        }
        self._bad([], "invalid_simulate_request")
        self._bad({**good, "extra_field": 1})
        self._bad({**good, "model": ""})
        self._bad({**good, "provider_id": "Bad Provider"})
        self._bad({**good, "native_format": "unknown"})
        self._bad({**good, "usage": {}})
        self._bad({**good, "usage": {"input_tokens": -1}})
        self._bad({**good, "usage": {"input_tokens": True}})
        self._bad({**good, "usage": {"Bad Meter": 1}})
        self._bad({**good, "ts": "2026-12-16 08:00:00"})
        self._bad({**good, "context": "nope"})
        self._bad({**good, "context": {"deep": {"a": {"b": {"c": {"d": {"e": 1}}}}}}})
        self._bad({**good, "rule": {"pricing_model_type": "rule_set", "rule_json": {}}, "rule_id": "x"})
        self._bad({**good, "rule_version": 1})
        self._bad({**good, "rule_id": "x", "rule_version": True})
        self._bad({**good, "rule_id": "x", "rule_version": 0})
        self._bad({**good, "rule": "nope"})
        self._bad({**good, "rule": {"pricing_model_type": "rule_set"}})
        self._bad({**good, "rule": {"pricing_model_type": "rule_set", "rule_json": {}, "extra": 1}})
        self._bad({**good, "rule": {"pricing_model_type": 1, "rule_json": {}}})
        self._bad({**good, "rule_id": "Bad Id"})
        self._bad({**good, "base_price_id": "Bad Id"})
        self._bad({**good, "currency": "EUR"})
        self._bad({**good, "currency": "CNY"}, "pricing_currency_mismatch")

    def test_store_missing_and_unmigrated_guards(self):
        with self.assertRaises(sim.SimulateError) as ctx:
            sim.simulate(str(Path(self.tmp.name) / "missing.db"), str(self.registry), {
                "model": "deepseek-flash", "usage": {"input_tokens": 1},
            })
        self.assertEqual((ctx.exception.status, ctx.exception.code), (503, "pricing_not_ready"))
        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(sim.SimulateError) as ctx:
            sim.simulate(str(empty), str(self.registry), {
                "model": "deepseek-flash", "usage": {"input_tokens": 1},
            })
        self.assertEqual((ctx.exception.status, ctx.exception.code), (503, "pricing_not_ready"))
        # 管理库缺 price_rules 表
        no_rules = Path(self.tmp.name) / "no-rules.db"
        AuthStore(no_rules).initialize()
        conn = sqlite3.connect(no_rules)
        conn.execute("DROP TABLE price_rules")
        conn.commit()
        conn.close()
        with self.assertRaises(sim.SimulateError) as ctx:
            sim.simulate(str(no_rules), str(self.registry), {
                "model": "deepseek-flash", "usage": {"input_tokens": 1},
            })
        self.assertEqual((ctx.exception.status, ctx.exception.code), (503, "pricing_not_ready"))
        # 管理库为空而登记库仍有旧价格数据：迁移保护
        legacy_registry = Path(self.tmp.name) / "legacy-reg.db"
        empty_admin = Path(self.tmp.name) / "fresh-admin.db"
        AuthStore(empty_admin).initialize()
        conn = sqlite3.connect(legacy_registry)
        conn.execute(
            "CREATE TABLE model_prices (id TEXT NOT NULL, version INTEGER NOT NULL, provider_id TEXT NOT NULL DEFAULT '',"
            " model TEXT NOT NULL, native_format TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT 'USD',"
            " input_price_micros INTEGER NOT NULL, output_price_micros INTEGER NOT NULL, cache_read_price_micros INTEGER NOT NULL,"
            " cache_write_price_micros INTEGER, effective_from TEXT NOT NULL, effective_to TEXT, note TEXT,"
            " created_at TEXT NOT NULL, change_id TEXT, PRIMARY KEY (id, version))"
        )
        conn.execute(
            "INSERT INTO model_prices VALUES ('old',1,'','m','','USD',1,1,1,NULL,'2026-01-01T00:00:00Z',NULL,NULL,'2026-01-01T00:00:00Z',NULL)"
        )
        conn.commit()
        conn.close()
        with self.assertRaises(sim.SimulateError) as ctx:
            sim.simulate(str(empty_admin), str(legacy_registry), {
                "model": "m", "usage": {"input_tokens": 1},
            })
        self.assertEqual((ctx.exception.status, ctx.exception.code), (503, "prices_not_ready"))

    def test_simulate_is_read_only_and_route_guard_registered(self):
        self.insert_rule({
            "id": "ro-rule", "version": 1, "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD", "base_price_id": "ds-flash",
            "rule_json": {"include_base_price": True},
        })
        before = hashlib.sha256(self.admin.read_bytes()).hexdigest()
        self.request(rule_id="ro-rule", usage={"input_tokens": 1000})
        self.request()
        after = hashlib.sha256(self.admin.read_bytes()).hexdigest()
        self.assertEqual(before, after, "试算不能写管理库")
        conn = sqlite3.connect(self.admin)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM pricing_changes").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM price_rules").fetchone()[0], 1)
        conn.close()
        self.assertEqual(classify_route("POST", "/api/pricing/simulate"), ("action", "config.read"))
        self.assertIsNone(classify_route("GET", "/api/pricing/simulate"))


if __name__ == "__main__":
    unittest.main()
