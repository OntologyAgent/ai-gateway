"""V1.2 WP5C-1：官方计价模板 JSON 校验与匹配纯函数测试。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from server.pricing import engine as engine
from server.pricing import templates as templates


SEVEN_PRESETS = {"deepseek", "openai", "anthropic", "openrouter", "moonshot", "zhipu", "minimax"}
USD_PRESETS = {"openai", "anthropic", "openrouter"}
CNY_PRESETS = {"deepseek", "moonshot", "zhipu", "minimax"}


def base_entry(**overrides):
    entry = {
        "draft_id": "demo-model-usd",
        "preset_id": "deepseek",
        "model": "demo-model",
        "native_format": "",
        "currency": "USD",
        "base_price": {
            "input_price_micros": 300000,
            "output_price_micros": 1200000,
            "cache_read_price_micros": 6000,
            "cache_write_price_micros": None,
        },
        "source": {
            "label": "官方定价页",
            "url": "https://example.test/pricing",
            "captured_at": "2026-12-15",
        },
    }
    entry.update(overrides)
    return entry


def document(*entries, version="2026-12-16.test"):
    return {"template_version": version, "entries": list(entries) if entries else [base_entry()]}


class ShippedCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = templates.load_template_catalog()
        cls.entries = cls.catalog["entries"]

    def test_version_and_seven_vendors_covered(self):
        self.assertTrue(self.catalog["template_version"])
        preset_ids = {entry["preset_id"] for entry in self.entries}
        self.assertTrue(SEVEN_PRESETS.issubset(preset_ids), preset_ids)
        self.assertEqual(len(self.entries), len({entry["draft_id"] for entry in self.entries}))
        for entry in self.entries:
            self.assertTrue(entry["base_price"] is not None or entry["rule"] is not None, entry["draft_id"])
            self.assertTrue(entry["unmodeled_terms"], entry["draft_id"])
            expected_date = "2026-12-18" if entry["preset_id"] == "deepseek" else "2026-12-15"
            self.assertEqual(entry["source"]["captured_at"], expected_date)
            self.assertTrue(entry["source"]["url"].startswith("https://"), entry["draft_id"])
            self.assertTrue(entry["source"]["label"])

    def test_currencies_and_scopes(self):
        for entry in self.entries:
            if entry["preset_id"] in USD_PRESETS:
                self.assertEqual(entry["currency"], "USD", entry["draft_id"])
            if entry["preset_id"] in CNY_PRESETS:
                self.assertEqual(entry["currency"], "CNY", entry["draft_id"])
            self.assertIn(entry["native_format"], ("", "anthropic_messages", "openai_chat", "openai_responses"))
            if entry["base_price"] is not None:
                for key in ("input_price_micros", "output_price_micros", "cache_read_price_micros"):
                    value = entry["base_price"][key]
                    self.assertIsInstance(value, int, f"{entry['draft_id']}.{key}")
                    self.assertGreaterEqual(value, 0)
                    self.assertLessEqual(value, 1_000_000_000)

    def test_rule_drafts_validate_and_evaluate(self):
        rule_entries = [entry for entry in self.entries if entry["rule"] is not None]
        self.assertTrue(rule_entries)
        for entry in rule_entries:
            rule = entry["rule"]
            engine.validate_rule_document(rule["pricing_model_type"], rule["rule_json"])
        # DeepSeek 峰谷：工作日 10:00 上海为峰时全价，20:00 与周六 10:00 为错峰半价
        deepseek = templates.match_templates(self.catalog, preset_id="deepseek", model="deepseek-flash")[0]
        base = {
            "id": "deepseek-flash", "version": 1, "provider_id": "deepseek",
            "model": "deepseek-flash", "native_format": "", "currency": "CNY",
            **deepseek["base_price"],
        }
        rule_json = deepseek["rule"]["rule_json"]
        peak = engine.evaluate_rule_document(
            "rule_set", rule_json, meters={"input_tokens": 1000}, context={},
            event_time="2026-12-16T02:00:00Z", base_price=base, currency="CNY",
        )
        off_peak = engine.evaluate_rule_document(
            "rule_set", rule_json, meters={"input_tokens": 1000}, context={},
            event_time="2026-12-16T12:00:00Z", base_price=base, currency="CNY",
        )
        weekend = engine.evaluate_rule_document(
            "rule_set", rule_json, meters={"input_tokens": 1000}, context={},
            event_time="2026-12-19T02:00:00Z", base_price=base, currency="CNY",
        )
        self.assertEqual(peak["status"], "priced")
        self.assertEqual(peak["total_micros"], 2000)
        self.assertNotIn("modifier:off_peak_half", peak["price_tags"])
        self.assertEqual(off_peak["total_micros"], 1000)
        self.assertIn("modifier:off_peak_half", off_peak["price_tags"])
        self.assertEqual(weekend["total_micros"], 1000)
        self.assertIn("modifier:off_peak_half", weekend["price_tags"])

    def test_matching_shipped_catalog(self):
        matched = templates.match_templates(
            self.catalog, preset_id="deepseek", model="deepseek-flash", native_format="anthropic_messages", currency="CNY"
        )
        self.assertEqual([entry["draft_id"] for entry in matched], ["deepseek-deepseek-flash"])
        openai_chat = templates.match_templates(
            self.catalog, preset_id="deepseek", model="deepseek-flash", native_format="openai_chat", currency="CNY"
        )
        self.assertEqual([entry["draft_id"] for entry in openai_chat], ["deepseek-deepseek-flash"])
        openai_responses = templates.match_templates(
            self.catalog, preset_id="deepseek", model="deepseek-flash", native_format="openai_responses", currency="CNY"
        )
        self.assertEqual([entry["draft_id"] for entry in openai_responses], ["deepseek-deepseek-flash"])
        alias = templates.match_templates(self.catalog, preset_id="deepseek", model="deepseek-v4-flash")
        self.assertEqual([entry["draft_id"] for entry in alias], ["deepseek-deepseek-flash"])
        # 通用协议条目可匹配具体协议面；限定协议的条目不被其它协议面匹配
        openai = templates.match_templates(self.catalog, preset_id="openai", model="gpt-6.3-astra", native_format="openai_responses")
        self.assertEqual([entry["draft_id"] for entry in openai], ["openai-gpt-6.3-astra"])
        anthropic_other = templates.match_templates(self.catalog, preset_id="anthropic", model="claude-sonnet", native_format="openai_chat")
        self.assertEqual(anthropic_other, [])
        anthropic_ok = templates.match_templates(self.catalog, preset_id="anthropic", model="claude-sonnet", native_format="anthropic_messages")
        self.assertEqual([entry["draft_id"] for entry in anthropic_ok], ["anthropic-claude-sonnet"])
        # 币种过滤与精确匹配
        self.assertEqual(templates.match_templates(self.catalog, preset_id="deepseek", model="deepseek-flash", currency="USD"), [])
        self.assertEqual(templates.match_templates(self.catalog, preset_id="deepseek", model="deepseek"), [])
        self.assertEqual(templates.match_templates(self.catalog, preset_id="deepseek", model="DeepSeek-Flash"), [])
        self.assertEqual(templates.match_templates(self.catalog, preset_id="no-such-preset", model="deepseek-flash"), [])
        self.assertEqual(templates.match_templates(self.catalog, preset_id="", model="deepseek-flash"), [])
        self.assertEqual(templates.match_templates(self.catalog, preset_id="deepseek", model=""), [])
        self.assertEqual(templates.get_template_entry(self.catalog, "deepseek-deepseek-flash")["model"], "deepseek-flash")
        self.assertIsNone(templates.get_template_entry(self.catalog, "no-such-draft"))


class ValidationTests(unittest.TestCase):
    def test_valid_document_normalizes_defaults_and_time(self):
        entry = base_entry(
            model_aliases=["demo-alias"],
            effective_from_hint="2027-01-01T00:00:00+08:00",
            suggested_price_id="demo-price",
            suggested_rule_id="demo-rule",
            note="官方标准价",
            unmodeled_terms=["峰谷时段未建模"],
            rule={"pricing_model_type": "rule_set", "rule_json": {"include_base_price": True}},
        )
        catalog = templates.parse_template_catalog(document(entry))
        self.assertEqual(catalog["template_version"], "2026-12-16.test")
        out = catalog["entries"][0]
        self.assertEqual(out["model_aliases"], ["demo-alias"])
        self.assertEqual(out["effective_from_hint"], "2026-12-31T16:00:00Z")
        self.assertEqual(out["suggested_price_id"], "demo-price")
        self.assertEqual(out["suggested_rule_id"], "demo-rule")
        self.assertEqual(out["unmodeled_terms"], ["峰谷时段未建模"])
        self.assertEqual(out["rule"]["pricing_model_type"], "rule_set")
        self.assertIsNone(out["base_price"]["cache_write_price_micros"])

        minimal = templates.parse_template_catalog(document(base_entry()))["entries"][0]
        self.assertEqual(minimal["model_aliases"], [])
        self.assertIsNone(minimal["effective_from_hint"])
        self.assertIsNone(minimal["note"])
        self.assertIsNone(minimal["rule"])
        self.assertEqual(minimal["unmodeled_terms"], [])

    def test_rejects_bad_top_level(self):
        cases = [
            ("not-dict", []),
            ("missing-version", {"entries": [base_entry()]}),
            ("missing-entries", {"template_version": "v1"}),
            ("unknown-top", {"template_version": "v1", "entries": [base_entry()], "extra": 1}),
            ("empty-entries", {"template_version": "v1", "entries": []}),
            ("non-list-entries", {"template_version": "v1", "entries": {}}),
            ("bad-version-space", document(version="bad version")),
            ("bad-version-long", document(version="v" * 65)),
            ("too-many-entries", document(*[base_entry(draft_id=f"d-{i}", model=f"m-{i}") for i in range(501)])),
        ]
        for label, doc in cases:
            with self.subTest(label=label):
                errors = templates.validate_template_document(doc)
                self.assertTrue(errors, label)
                with self.assertRaises(templates.TemplateCatalogError):
                    templates.parse_template_catalog(doc)

    def test_rejects_bad_entry_fields(self):
        long_text = "x" * 257
        cases = [
            ("draft-id-upper", {"draft_id": "Demo"}),
            ("draft-id-bad-char", {"draft_id": "demo/model"}),
            ("preset-id-upper", {"preset_id": "DeepSeek"}),
            ("preset-id-bad", {"preset_id": "deep seek"}),
            ("model-empty", {"model": ""}),
            ("model-space", {"model": " demo"}),
            ("model-control", {"model": "demo\nmodel"}),
            ("model-long", {"model": "m" * 129}),
            ("aliases-not-list", {"model_aliases": "demo"}),
            ("alias-same-as-model", {"model_aliases": ["demo-model"]}),
            ("alias-duplicate", {"model_aliases": ["a1", "a1"]}),
            ("alias-control", {"model_aliases": ["a\tb"]}),
            ("native-format", {"native_format": "grpc"}),
            ("currency", {"currency": "EUR"}),
            ("unknown-field", {"extra": 1}),
            ("suggested-price-id", {"suggested_price_id": "Bad Id"}),
            ("suggested-rule-id", {"suggested_rule_id": "R1"}),
            ("note-too-long", {"note": long_text}),
            ("note-control", {"note": "a\nb"}),
            ("terms-not-list", {"unmodeled_terms": "x"}),
            ("terms-empty-item", {"unmodeled_terms": [""]}),
            ("terms-control", {"unmodeled_terms": ["a\nb"]}),
            ("terms-too-many", {"unmodeled_terms": [f"term {i}" for i in range(33)]}),
            ("effective-bad", {"effective_from_hint": "2027-01-01 00:00:00"}),
            ("effective-old", {"effective_from_hint": "1969-12-31T23:59:59Z"}),
            ("source-missing", {"source": None}),
            ("source-http", {"source": {"label": "x", "url": "http://example.test", "captured_at": "2026-12-15"}}),
            ("source-userinfo", {"source": {"label": "x", "url": "https://u:p@example.test", "captured_at": "2026-12-15"}}),
            ("source-date", {"source": {"label": "x", "url": "https://example.test", "captured_at": "2026/12/15"}}),
            ("source-date-invalid", {"source": {"label": "x", "url": "https://example.test", "captured_at": "2026-02-30"}}),
            ("source-label-empty", {"source": {"label": "", "url": "https://example.test", "captured_at": "2026-12-15"}}),
        ]
        for label, override in cases:
            with self.subTest(label=label):
                errors = templates.validate_template_document(document(base_entry(**override)))
                self.assertTrue(errors, label)

    def test_rejects_base_price_and_rule_errors(self):
        cases = [
            ("no-base-no-rule", {"base_price": None}),
            ("unknown-base-key", {"base_price": {"input_price_micros": 1, "output_price_micros": 1, "cache_read_price_micros": 1, "x": 1}}),
            ("missing-required-rate", {"base_price": {"input_price_micros": 1, "output_price_micros": 1}}),
            ("bool-rate", {"base_price": {"input_price_micros": True, "output_price_micros": 1, "cache_read_price_micros": 1}}),
            ("negative-rate", {"base_price": {"input_price_micros": -1, "output_price_micros": 1, "cache_read_price_micros": 1}}),
            ("huge-rate", {"base_price": {"input_price_micros": 1_000_000_001, "output_price_micros": 1, "cache_read_price_micros": 1}}),
            ("bad-cache-write", {"base_price": {"input_price_micros": 1, "output_price_micros": 1, "cache_read_price_micros": 1, "cache_write_price_micros": "10"}}),
            ("rule-unknown-type", {"rule": {"pricing_model_type": "no_such_type", "rule_json": {}}}),
            ("rule-non-object", {"rule": {"pricing_model_type": "rule_set", "rule_json": []}}),
            ("rule-unknown-key", {"rule": {"pricing_model_type": "rule_set", "rule_json": {}, "extra": 1}}),
            ("rule-invalid-doc", {"rule": {"pricing_model_type": "rule_set", "rule_json": {"include_base_price": "yes"}}}),
            ("rule-bad-cel", {"rule": {"pricing_model_type": "rule_set", "rule_json": {"credits": [{"id": "bad", "primitive": "cel_expression", "params": {"expression": "1 +"}}]}}}),
            ("rule-too-large", {"rule": {"pricing_model_type": "rule_set", "rule_json": {"include_base_price": True, "x": "a" * 70000}}}),
        ]
        for label, override in cases:
            with self.subTest(label=label):
                errors = templates.validate_template_document(document(base_entry(**override)))
                self.assertTrue(errors, label)

    def test_rejects_duplicate_ids_and_logical_keys(self):
        duplicated_id = document(base_entry(), base_entry(draft_id="demo-model-usd", model="other-model"))
        self.assertTrue(any("编号重复" in item for item in templates.validate_template_document(duplicated_id)))

        duplicated_key = document(base_entry(), base_entry(draft_id="second-draft"))
        self.assertTrue(any("逻辑键重复" in item for item in templates.validate_template_document(duplicated_key)))

        alias_conflict = document(
            base_entry(draft_id="first-draft", model="model-a"),
            base_entry(draft_id="second-draft", model="model-b", model_aliases=["model-a"]),
        )
        self.assertTrue(any("逻辑键重复" in item for item in templates.validate_template_document(alias_conflict)))

        alias_duplicate = document(
            base_entry(draft_id="first-draft", model="model-a", model_aliases=["shared-alias"]),
            base_entry(draft_id="second-draft", model="model-b", model_aliases=["shared-alias"]),
        )
        self.assertTrue(any("逻辑键重复" in item for item in templates.validate_template_document(alias_duplicate)))

        # 不同协议面、不同币种、不同模型键不冲突
        distinct = document(
            base_entry(draft_id="a-generic", model="m", native_format=""),
            base_entry(draft_id="a-anthropic", model="m", native_format="anthropic_messages"),
            base_entry(draft_id="a-cny", model="m", currency="CNY"),
            base_entry(draft_id="b-model", model="other"),
        )
        self.assertEqual(templates.validate_template_document(distinct), [])

    def test_match_sort_prefers_exact_protocol_and_is_pure(self):
        catalog = templates.parse_template_catalog(document(
            base_entry(draft_id="z-generic", model="m", native_format=""),
            base_entry(draft_id="a-exact", model="m", native_format="anthropic_messages"),
        ))
        snapshot = copy.deepcopy(catalog)
        matched = templates.match_templates(catalog, preset_id="deepseek", model="m", native_format="anthropic_messages")
        self.assertEqual([entry["draft_id"] for entry in matched], ["a-exact", "z-generic"])
        no_format = templates.match_templates(catalog, preset_id="deepseek", model="m")
        self.assertEqual([entry["draft_id"] for entry in no_format], ["a-exact", "z-generic"])
        self.assertEqual(catalog, snapshot)


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_and_bad_json_and_oversize_raise(self):
        with self.assertRaises(templates.TemplateCatalogError):
            templates.load_template_catalog(self.root / "missing.json")

        bad = self.root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(templates.TemplateCatalogError):
            templates.load_template_catalog(bad)

        nan = self.root / "nan.json"
        nan.write_text('{"template_version":"v1","entries":[],"n":NaN}', encoding="utf-8")
        with self.assertRaises(templates.TemplateCatalogError):
            templates.load_template_catalog(nan)

        huge = self.root / "huge.json"
        huge.write_bytes(b" " * (templates.MAX_TEMPLATE_BYTES + 1))
        with self.assertRaises(templates.TemplateCatalogError):
            templates.load_template_catalog(huge)

    def test_load_valid_file_and_default_path_exists(self):
        self.assertTrue(templates.DEFAULT_TEMPLATE_PATH.is_file())
        path = self.root / "valid.json"
        path.write_text(json.dumps(document()), encoding="utf-8")
        loaded = templates.load_template_catalog(path)
        self.assertEqual(loaded["entries"][0]["draft_id"], "demo-model-usd")
        # 默认文件可以重复加载，结果一致
        first = templates.load_template_catalog()
        second = templates.load_template_catalog()
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
