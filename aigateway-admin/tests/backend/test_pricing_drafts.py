"""V1.2 WP5C-2：官方计价草案解析服务单测（版本推导、权限/错误映射与 MiniMax 兜底）。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import main
from server.chat import routes as chat
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.auth import permissions as permissions
from server.pricing import service as pricing
from server.pricing import drafts as pricing_drafts
from server.pricing import templates as pricing_templates
from server.pricing import templates as templates
from server.auth.store import AuthStore
from server.tracking import store as tracking_store


def custom_entry(**overrides):
    entry = {
        "draft_id": "custom-model",
        "preset_id": "deepseek",
        "model": "custom-model",
        "native_format": "",
        "currency": "CNY",
        "base_price": {
            "input_price_micros": 100000,
            "output_price_micros": 200000,
            "cache_read_price_micros": 10000,
            "cache_write_price_micros": None,
        },
        "rule": {"pricing_model_type": "rule_set", "rule_json": {"include_base_price": True}},
        "source": {
            "label": "测试官方定价页",
            "url": "https://example.test/pricing",
            "captured_at": "2026-12-15",
        },
    }
    entry.update(overrides)
    return entry


def custom_catalog(*entries):
    return templates.parse_template_catalog(
        {"template_version": "2026-12-16.test", "entries": list(entries)}
    )


class DraftTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        self.registry = Path(self.tmp.name) / "reg.db"
        AuthStore(self.admin).initialize()
        self._write_registry(
            [
                ("deepseek", "DeepSeek", "DEEPSEEK_API_KEY", 1, "deepseek"),
                ("minimax", "MiniMax", "MINIMAX_API_KEY", 1, "custom"),
                ("zhipu-code", "智谱 Coding", "ZHIPU_CODE_API_KEY", 1, "zhipu-coding"),
                ("ds-prod", "DeepSeek 生产", "DS_PROD_API_KEY", 1, "deepseek"),
                ("minimax-lite", "MiniMax Lite", "MINIMAX_LITE_API_KEY", 1, "custom"),
            ]
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _write_registry(self, rows, *, include_type=True, path=None):
        target = Path(path) if path is not None else self.registry
        if target.exists():
            target.unlink()
        conn = sqlite3.connect(target)
        if include_type:
            conn.execute(
                "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
                " credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT DEFAULT 'custom')"
            )
            conn.executemany("INSERT INTO providers VALUES (?, ?, ?, ?, ?)", rows)
        else:
            conn.execute(
                "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
                " credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO providers VALUES (?, ?, ?, ?)",
                [tuple(row[:4]) for row in rows],
            )
        conn.commit()
        conn.close()

    def insert_price(self, **overrides):
        row = {
            "id": "deepseek-deepseek-flash",
            "version": 1,
            "provider_id": "deepseek",
            "model": "deepseek-flash",
            "native_format": "",
            "currency": "CNY",
            "input_price_micros": 2000000,
            "output_price_micros": 8000000,
            "cache_read_price_micros": 40000,
            "cache_write_price_micros": None,
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_to": None,
            "note": None,
            "created_at": "2026-01-01T00:00:00Z",
            "change_id": "chg-price",
        }
        row.update(overrides)
        conn = sqlite3.connect(self.admin)
        conn.execute(
            f"INSERT INTO model_prices ({', '.join(pricing.PRICE_COLUMNS)})"
            f" VALUES ({', '.join('?' for _ in pricing.PRICE_COLUMNS)})",
            tuple(row.get(column) for column in pricing.PRICE_COLUMNS),
        )
        conn.commit()
        conn.close()

    def insert_rule(self, **overrides):
        row = {
            "id": "deepseek-deepseek-flash-rule",
            "version": 1,
            "provider_id": "deepseek",
            "model": "deepseek-flash",
            "native_format": "",
            "currency": "CNY",
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_to": None,
            "base_price_id": "deepseek-deepseek-flash",
            "pricing_model_type": "rule_set",
            "rule_json": json.dumps({"include_base_price": True}),
            "note": None,
            "created_at": "2026-01-01T00:00:00Z",
            "change_id": "chg-rule",
        }
        row.update(overrides)
        conn = sqlite3.connect(self.admin)
        conn.execute(
            f"INSERT INTO price_rules ({', '.join(pricing.RULE_COLUMNS)})"
            f" VALUES ({', '.join('?' for _ in pricing.RULE_COLUMNS)})",
            tuple(row.get(column) for column in pricing.RULE_COLUMNS),
        )
        conn.commit()
        conn.close()

    def counts(self):
        conn = sqlite3.connect(self.admin)
        try:
            return {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("model_prices", "price_rules", "pricing_changes")
            }
        finally:
            conn.close()

    def resolve(self, **kwargs):
        params = {"provider_id": "deepseek", "model": "deepseek-flash"}
        params.update(kwargs)
        return pricing_drafts.resolve_drafts(
            str(self.admin), str(self.registry), **params
        )


class QueryValidationTests(DraftTestBase):
    def test_invalid_query_fields_raise_422(self):
        cases = [
            ("provider_id", {"provider_id": None}),
            ("provider_id", {"provider_id": ""}),
            ("provider_id", {"provider_id": "DeepSeek"}),
            ("provider_id", {"provider_id": "bad id"}),
            ("provider_id", {"provider_id": "a" * 65}),
            ("model", {"model": None}),
            ("model", {"model": ""}),
            ("model", {"model": " deepseek-flash"}),
            ("model", {"model": "deepseek-flash\n"}),
            ("model", {"model": "m" * 129}),
            ("preset_id", {"preset_id": "DeepSeek"}),
            ("preset_id", {"preset_id": "bad preset"}),
            ("preset_id", {"preset_id": "a" * 65}),
            ("preset_id", {"preset_id": 123}),
            ("native_format", {"native_format": "grpc"}),
            ("currency", {"currency": "EUR"}),
        ]
        for expected_field, overrides in cases:
            params = {"provider_id": "deepseek", "model": "deepseek-flash"}
            params.update(overrides)
            with self.subTest(field=expected_field, overrides=overrides):
                with self.assertRaises(pricing_drafts.PricingDraftError) as ctx:
                    pricing_drafts.resolve_drafts(
                        str(self.admin), str(self.registry), **params
                    )
                exc = ctx.exception
                self.assertEqual(exc.code, "invalid_draft_query")
                self.assertEqual(exc.status, 422)
                self.assertEqual(exc.field, expected_field)
                self.assertTrue(exc.detail)

    def test_empty_optional_params_and_lowercase_currency_are_accepted(self):
        result = self.resolve(
            provider_id="moonshot",
            model="kimi-k3",
            preset_id="",
            native_format="",
            currency="cny",
        )
        self.assertEqual([draft["draft_id"] for draft in result["drafts"]], ["moonshot-kimi-k3"])
        self.assertEqual(result["drafts"][0]["match"]["currency"], "CNY")


class NoMatchAndReadOnlyTests(DraftTestBase):
    def test_no_match_returns_empty_and_does_not_write(self):
        before = self.counts()
        result = self.resolve(model="no-such-model", now=1797400000.0)
        self.assertEqual(result["drafts"], [])
        self.assertEqual(result["template_version"], "2026-12-18.1")
        self.assertEqual(result["sampled_at"], pricing.utc_now_iso(1797400000.0))
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.resolve(model="deepseek-fl", now=1797400000.0)["drafts"], [])
        self.assertEqual(self.resolve(model="DeepSeek-Flash")["drafts"], [])
        self.assertEqual(self.resolve(model="deepseek-flash", preset_id="no-such-preset")["drafts"], [])
        self.assertEqual(self.counts(), before)


class NewDraftTests(DraftTestBase):
    def test_new_deepseek_draft_shape_and_read_only(self):
        before = self.counts()
        result = self.resolve(now=1797400000.0)
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(result["drafts"]), 1)
        draft = result["drafts"][0]
        self.assertEqual(draft["draft_id"], "deepseek-deepseek-flash")
        self.assertEqual(draft["source"]["kind"], "official_template")
        self.assertEqual(draft["source"]["captured_at"], "2026-12-18")
        self.assertTrue(draft["source"]["url"].startswith("https://"))
        self.assertEqual(draft["source"]["template_version"], "2026-12-18.1")
        self.assertEqual(
            draft["match"],
            {
                "provider_id": "deepseek",
                "preset_id": "deepseek",
                "model": "deepseek-flash",
                "native_format": "",
                "currency": "CNY",
            },
        )
        price = draft["base_price"]
        self.assertIsNotNone(price)
        self.assertEqual(price["mode"], "new")
        self.assertEqual(price["entry_id"], "deepseek-deepseek-flash")
        self.assertIsNone(price["latest_version"])
        self.assertEqual(price["suggested_effective_from"], "2026-12-16T05:46:40Z")
        fields = price["fields"]
        self.assertEqual(fields["id"], "deepseek-deepseek-flash")
        self.assertEqual(fields["provider_id"], "deepseek")
        self.assertEqual(fields["model"], "deepseek-flash")
        self.assertEqual(fields["native_format"], "")
        self.assertEqual(fields["currency"], "CNY")
        self.assertEqual(fields["input_price_micros"], 2000000)
        self.assertEqual(fields["output_price_micros"], 8000000)
        self.assertEqual(fields["cache_read_price_micros"], 40000)
        self.assertIsNone(fields["cache_write_price_micros"])
        self.assertEqual(fields["effective_from"], "2026-12-16T05:46:40Z")
        self.assertIsNone(fields["effective_to"])
        self.assertIn("峰时", fields["note"])
        rule = draft["rule"]
        self.assertIsNotNone(rule)
        self.assertEqual(rule["mode"], "new")
        self.assertEqual(rule["entry_id"], "deepseek-deepseek-flash-rule")
        self.assertIsNone(rule["latest_version"])
        rule_fields = rule["fields"]
        self.assertEqual(rule_fields["id"], "deepseek-deepseek-flash-rule")
        self.assertEqual(rule_fields["base_price_id"], "deepseek-deepseek-flash")
        self.assertEqual(rule_fields["pricing_model_type"], "rule_set")
        self.assertIn("modifiers", rule_fields["rule_json"])
        self.assertEqual(rule_fields["effective_from"], "2026-12-16T05:46:40Z")
        self.assertEqual(draft["review_reasons"], [])
        self.assertTrue(draft["needs_review"])
        self.assertTrue(draft["unmodeled_terms"])
        # 结果可 JSON 序列化且重复调用一致（只读、确定性）
        self.assertEqual(json.loads(json.dumps(result, ensure_ascii=False)), result)
        self.assertEqual(self.resolve(now=1797400000.0), result)

    def test_alias_protocol_currency_matching_and_scopes(self):
        alias = self.resolve(model="deepseek-v4-flash", now=1797400000.0)["drafts"][0]
        self.assertEqual(alias["draft_id"], "deepseek-deepseek-flash")
        self.assertEqual(alias["match"]["model"], "deepseek-v4-flash")
        self.assertEqual(alias["base_price"]["entry_id"], "deepseek-deepseek-v4-flash")
        self.assertEqual(alias["base_price"]["fields"]["model"], "deepseek-v4-flash")
        self.assertEqual(alias["rule"]["fields"]["base_price_id"], "deepseek-deepseek-v4-flash")

        protocol = self.resolve(model="deepseek-flash", native_format="anthropic_messages")["drafts"]
        self.assertEqual([item["draft_id"] for item in protocol], ["deepseek-deepseek-flash"])
        chat_protocol = self.resolve(model="deepseek-flash", native_format="openai_chat")["drafts"]
        self.assertEqual([item["draft_id"] for item in chat_protocol], ["deepseek-deepseek-flash"])
        openai = self.resolve(
            provider_id="openai", model="gpt-6.3-astra", native_format="openai_responses"
        )["drafts"]
        self.assertEqual([item["draft_id"] for item in openai], ["openai-gpt-6.3-astra"])
        anthropic_other = self.resolve(
            provider_id="anthropic", model="claude-sonnet", native_format="openai_chat"
        )["drafts"]
        self.assertEqual(anthropic_other, [])
        anthropic_ok = self.resolve(
            provider_id="anthropic", model="claude-sonnet", native_format="anthropic_messages"
        )["drafts"]
        self.assertEqual([item["draft_id"] for item in anthropic_ok], ["anthropic-claude-sonnet"])
        self.assertEqual(self.resolve(model="deepseek-flash", currency="USD")["drafts"], [])
        self.assertEqual(
            [item["draft_id"] for item in self.resolve(model="deepseek-flash", currency="CNY")["drafts"]],
            ["deepseek-deepseek-flash"],
        )


class NextVersionAndHintTests(DraftTestBase):
    def test_existing_price_and_rule_produce_next_version(self):
        self.insert_price(id="ds-flash-custom")
        self.insert_rule(id="ds-flash-custom-rule", base_price_id="ds-flash-custom", version=1)
        self.insert_rule(
            id="ds-flash-custom-rule", base_price_id="ds-flash-custom", version=2,
            effective_from="2026-06-01T00:00:00Z", change_id="chg-rule-2",
        )
        before = self.counts()
        draft = self.resolve()["drafts"][0]
        self.assertEqual(self.counts(), before)
        self.assertEqual(draft["base_price"]["mode"], "next_version")
        self.assertEqual(draft["base_price"]["entry_id"], "ds-flash-custom")
        self.assertEqual(draft["base_price"]["latest_version"], 1)
        self.assertEqual(draft["base_price"]["fields"]["id"], "ds-flash-custom")
        self.assertEqual(draft["rule"]["mode"], "next_version")
        self.assertEqual(draft["rule"]["entry_id"], "ds-flash-custom-rule")
        self.assertEqual(draft["rule"]["latest_version"], 2)
        self.assertEqual(draft["rule"]["fields"]["base_price_id"], "ds-flash-custom")
        self.assertEqual(draft["review_reasons"], [])

    def test_valid_hint_collisions_and_review_flags(self):
        # 同编号已被其它范围占用：建议编号追加后缀
        self.insert_price(id="custom-model", provider_id="deepseek", model="other-model")
        self.insert_rule(id="custom-model-rule", provider_id="deepseek", model="other-model")
        catalog = custom_catalog(
            custom_entry(
                effective_from_hint="2027-01-01T00:00:00+08:00",
                suggested_price_id="custom-model",
                suggested_rule_id="custom-model-rule",
                unmodeled_terms=[],
            )
        )
        before = self.counts()
        draft = self.resolve(model="custom-model", catalog=catalog)["drafts"][0]
        self.assertEqual(self.counts(), before)
        self.assertEqual(draft["base_price"]["mode"], "new")
        self.assertEqual(draft["base_price"]["entry_id"], "custom-model-2")
        self.assertEqual(draft["rule"]["entry_id"], "custom-model-rule-2")
        self.assertEqual(draft["base_price"]["suggested_effective_from"], "2026-12-31T16:00:00Z")
        self.assertEqual(draft["base_price"]["fields"]["effective_from"], "2026-12-31T16:00:00Z")
        self.assertEqual(draft["rule"]["fields"]["effective_from"], "2026-12-31T16:00:00Z")
        self.assertEqual(draft["review_reasons"], [])
        self.assertFalse(draft["needs_review"])
        self.assertEqual(draft["unmodeled_terms"], [])

    def test_hint_rejected_when_backdated_or_overlapping(self):
        self.insert_price(
            id="price-m1", model="m1", version=1,
            effective_from="2026-01-01T00:00:00Z", effective_to="2027-02-01T00:00:00Z",
        )
        self.insert_price(
            id="price-m1", model="m1", version=2,
            effective_from="2027-01-01T00:00:00Z", effective_to="2027-02-01T00:00:00Z",
            change_id="chg-m1",
        )
        self.insert_price(
            id="price-m2", model="m2", version=1,
            effective_from="2027-06-01T00:00:00Z",
        )
        catalog = custom_catalog(
            custom_entry(
                draft_id="custom-m1", model="m1",
                effective_from_hint="2027-01-15T00:00:00Z",
                unmodeled_terms=[],
            ),
            custom_entry(
                draft_id="custom-m2", model="m2",
                effective_from_hint="2027-01-01T00:00:00Z",
                unmodeled_terms=[],
            ),
        )
        m1 = self.resolve(model="m1", catalog=catalog)["drafts"][0]
        self.assertEqual(m1["base_price"]["mode"], "next_version")
        self.assertIsNone(m1["base_price"]["fields"]["effective_from"])
        self.assertIsNone(m1["base_price"]["suggested_effective_from"])
        self.assertEqual(m1["review_reasons"], ["effective_from_overlaps_latest"])
        self.assertTrue(m1["needs_review"])

        m2 = self.resolve(model="m2", catalog=catalog)["drafts"][0]
        self.assertIsNone(m2["base_price"]["fields"]["effective_from"])
        self.assertEqual(m2["review_reasons"], ["effective_from_must_be_after_latest"])
        self.assertTrue(m2["needs_review"])


class PresetFallbackTests(DraftTestBase):
    def test_minimax_fallback_by_provider_id_and_custom_preset(self):
        draft = self.resolve(provider_id="minimax", model="MiniMax-M4", now=1797400000.0)["drafts"]
        self.assertEqual(len(draft), 1)
        item = draft[0]
        self.assertEqual(item["draft_id"], "minimax-minimax-m4")
        self.assertEqual(item["match"]["preset_id"], "minimax")
        self.assertEqual(item["match"]["provider_id"], "minimax")
        self.assertEqual(item["match"]["currency"], "CNY")
        self.assertEqual(item["base_price"]["fields"]["provider_id"], "minimax")
        self.assertEqual(item["base_price"]["fields"]["model"], "MiniMax-M4")
        self.assertIsNone(item["rule"])

        explicit_custom = self.resolve(
            provider_id="minimax", model="MiniMax-M4", preset_id="custom"
        )["drafts"]
        self.assertEqual([d["draft_id"] for d in explicit_custom], ["minimax-minimax-m4"])

        # 登记库缺 type 列或接入方行不存在：仍按 provider_id 兜底
        self._write_registry(
            [("minimax", "MiniMax", "MINIMAX_API_KEY", 1, "custom")],
            include_type=False,
        )
        no_type = self.resolve(provider_id="minimax", model="MiniMax-M4")["drafts"]
        self.assertEqual([d["draft_id"] for d in no_type], ["minimax-minimax-m4"])

        self._write_registry([("deepseek", "DeepSeek", "DEEPSEEK_API_KEY", 1, "deepseek")])
        missing_row = self.resolve(provider_id="minimax", model="MiniMax-M4")["drafts"]
        self.assertEqual([d["draft_id"] for d in missing_row], ["minimax-minimax-m4"])

        # 同名相似但不精确的编号不模糊匹配
        self.assertEqual(
            self.resolve(provider_id="minimax-lite", model="MiniMax-M4")["drafts"], []
        )

    def test_explicit_preset_priority_and_registry_type_mapping(self):
        # 登记库 type=deepseek 的接入方按模板键匹配，但草案范围用实际 provider_id
        mapped = self.resolve(provider_id="ds-prod", model="deepseek-flash")["drafts"]
        self.assertEqual(len(mapped), 1)
        self.assertEqual(mapped[0]["match"]["preset_id"], "deepseek")
        self.assertEqual(mapped[0]["match"]["provider_id"], "ds-prod")
        self.assertEqual(mapped[0]["base_price"]["fields"]["provider_id"], "ds-prod")
        self.assertEqual(mapped[0]["base_price"]["entry_id"], "ds-prod-deepseek-flash")

        # 显式 preset_id 优先于登记库 type
        explicit = self.resolve(
            provider_id="minimax", model="deepseek-flash", preset_id="deepseek"
        )["drafts"]
        self.assertEqual([d["draft_id"] for d in explicit], ["deepseek-deepseek-flash"])
        self.assertEqual(explicit[0]["match"]["preset_id"], "deepseek")

        # type=coding 模板键不回落成标准 API 模板
        self.assertEqual(self.resolve(provider_id="zhipu-code", model="glm-5.4")["drafts"], [])


class ErrorMappingAndRouteTests(DraftTestBase):
    def test_rule_only_template_links_existing_price_or_none(self):
        catalog = custom_catalog(
            custom_entry(
                draft_id="rule-only", model="rule-only",
                base_price=None,
                rule={"pricing_model_type": "rule_set", "rule_json": {"include_base_price": True}},
                unmodeled_terms=[],
            )
        )
        draft = self.resolve(model="rule-only", catalog=catalog)["drafts"][0]
        self.assertIsNone(draft["base_price"])
        self.assertEqual(draft["rule"]["fields"]["base_price_id"], None)
        self.assertEqual(draft["rule"]["entry_id"], "deepseek-rule-only-rule")
        self.assertEqual(draft["review_reasons"], [])

        self.insert_price(id="rule-only-price", model="rule-only")
        linked = self.resolve(model="rule-only", catalog=catalog)["drafts"][0]
        self.assertIsNone(linked["base_price"])
        self.assertEqual(linked["rule"]["fields"]["base_price_id"], "rule-only-price")

    def test_db_and_template_readiness_errors(self):
        with self.assertRaises(pricing_drafts.PricingDraftError) as ctx:
            pricing_drafts.resolve_drafts(
                str(Path(self.tmp.name) / "missing.db"), str(self.registry),
                provider_id="deepseek", model="deepseek-flash",
            )
        self.assertEqual(ctx.exception.code, "pricing_not_ready")
        self.assertEqual(ctx.exception.status, 503)

        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(pricing_drafts.PricingDraftError) as ctx:
            pricing_drafts.resolve_drafts(
                str(empty), str(self.registry), provider_id="deepseek", model="deepseek-flash"
            )
        self.assertEqual(ctx.exception.code, "pricing_not_ready")
        self.assertEqual(ctx.exception.status, 503)

        with mock.patch.object(
            pricing_templates, "load_template_catalog",
            side_effect=pricing_templates.TemplateCatalogError("模板文件损坏"),
        ):
            with self.assertRaises(pricing_drafts.PricingDraftError) as ctx:
                pricing_drafts.resolve_drafts(
                    str(self.admin), str(self.registry), provider_id="deepseek", model="deepseek-flash"
                )
        self.assertEqual(ctx.exception.code, "pricing_drafts_not_ready")
        self.assertEqual(ctx.exception.status, 503)

    def test_route_permission_classification(self):
        self.assertEqual(
            permissions.classify_route("GET", "/api/pricing/official-drafts"),
            ("action", "config.read"),
        )
        self.assertIsNone(permissions.classify_route("POST", "/api/pricing/official-drafts"))
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(permissions.evaluate(role, "config.read").allowed, role)


class DraftLookupTests(DraftTestBase):
    def test_resolve_by_id_defaults_and_explicit_scope(self):
        draft = pricing_drafts.resolve_draft_by_id(
            str(self.admin), str(self.registry), "deepseek-deepseek-flash", now=1797400000.0
        )
        self.assertIsNotNone(draft)
        self.assertEqual(draft["draft_id"], "deepseek-deepseek-flash")
        self.assertEqual(
            draft["match"],
            {
                "provider_id": "deepseek",
                "preset_id": "deepseek",
                "model": "deepseek-flash",
                "native_format": "",
                "currency": "CNY",
            },
        )
        self.assertEqual(draft["base_price"]["mode"], "new")
        self.assertEqual(draft["base_price"]["entry_id"], "deepseek-deepseek-flash")
        self.assertEqual(draft["rule"]["entry_id"], "deepseek-deepseek-flash-rule")
        self.assertEqual(draft["rule"]["fields"]["base_price_id"], "deepseek-deepseek-flash")

        # 真实接入方编号与模板键不同：显式 provider_id 定位目标范围
        overridden = pricing_drafts.resolve_draft_by_id(
            str(self.admin), str(self.registry), "deepseek-deepseek-flash", provider_id="ds-prod"
        )
        self.assertEqual(overridden["match"]["provider_id"], "ds-prod")
        self.assertEqual(overridden["match"]["preset_id"], "deepseek")
        self.assertEqual(overridden["base_price"]["fields"]["provider_id"], "ds-prod")
        self.assertEqual(overridden["base_price"]["entry_id"], "ds-prod-deepseek-flash")

        # MiniMax 按 provider_id 兜底命中模板
        minimax = pricing_drafts.resolve_draft_by_id(
            str(self.admin), str(self.registry), "minimax-minimax-m4"
        )
        self.assertEqual(minimax["match"]["preset_id"], "minimax")
        self.assertEqual(minimax["match"]["currency"], "CNY")
        self.assertIsNone(minimax["rule"])

        self.assertIsNone(
            pricing_drafts.resolve_draft_by_id(str(self.admin), str(self.registry), "no-such-draft")
        )
        self.assertIsNone(
            pricing_drafts.resolve_draft_by_id(str(self.admin), str(self.registry), "")
        )
        self.assertIsNone(
            pricing_drafts.resolve_draft_by_id(
                str(self.admin), str(self.registry), "deepseek-deepseek-flash", currency="USD"
            )
        )

    def test_resolve_by_id_read_only_and_error_mapping(self):
        before = self.counts()
        pricing_drafts.resolve_draft_by_id(
            str(self.admin), str(self.registry), "deepseek-deepseek-flash"
        )
        self.assertEqual(self.counts(), before)
        with mock.patch.object(
            pricing_templates, "load_template_catalog",
            side_effect=pricing_templates.TemplateCatalogError("模板文件损坏"),
        ):
            with self.assertRaises(pricing_drafts.PricingDraftError) as ctx:
                pricing_drafts.resolve_draft_by_id(
                    str(self.admin), str(self.registry), "deepseek-deepseek-flash"
                )
        self.assertEqual(ctx.exception.code, "pricing_drafts_not_ready")
        missing = Path(self.tmp.name) / "missing.db"
        with self.assertRaises(pricing_drafts.PricingDraftError) as ctx:
            pricing_drafts.resolve_draft_by_id(
                str(missing), str(self.registry), "deepseek-deepseek-flash"
            )
        self.assertEqual(ctx.exception.code, "pricing_not_ready")


class DraftToolAndFormTests(DraftTestBase):
    def test_list_tool_summary_permissions_and_a2ui(self):
        result = chat_tools.dispatch("list_official_price_drafts", {"provider_id": "deepseek", "model": "deepseek-flash"})
        self.assertFalse(result["ok"])  # 未接管理库
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            before = self.counts()
            result = chat_tools.dispatch(
                "list_official_price_drafts", {"provider_id": "deepseek", "model": "deepseek-flash"}
            )
            self.assertEqual(self.counts(), before)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["template_version"], "2026-12-18.1")
            self.assertEqual(result["total"], 1)
            draft = result["drafts"][0]
            self.assertEqual(draft["draft_id"], "deepseek-deepseek-flash")
            self.assertEqual(draft["base_price"]["input_price_micros"], 2000000)
            self.assertEqual(draft["base_price"]["output_price_micros"], 8000000)
            self.assertEqual(draft["base_price"]["cache_read_price_micros"], 40000)
            self.assertIsNone(draft["base_price"]["cache_write_price_micros"])
            self.assertEqual(draft["rule"]["entry_id"], "deepseek-deepseek-flash-rule")
            self.assertEqual(draft["rule"]["pricing_model_type"], "rule_set")
            self.assertIn("include_base_price", draft["rule"]["rule_keys"])
            self.assertIn("modifiers", draft["rule"]["rule_keys"])
            self.assertEqual(draft["rule"]["rule_modifier_count"], 1)
            self.assertNotIn("rule_json", draft["rule"])
            self.assertNotIn("fields", draft["base_price"])
            self.assertTrue(draft["needs_review"])
            self.assertEqual(draft["review_reasons"], [])
            self.assertTrue(draft["unmodeled_terms"])
            self.assertTrue(draft["source"]["url"].startswith("https://"))
            self.assertNotIn("sk-", json.dumps(result, ensure_ascii=False))

            self.assertEqual(
                chat_tools.dispatch("list_official_price_drafts", {"provider_id": "deepseek"})["ok"], False
            )
            empty = chat_tools.dispatch(
                "list_official_price_drafts", {"provider_id": "deepseek", "model": "no-such-model"}
            )
            self.assertTrue(empty["ok"])
            self.assertEqual(empty["drafts"], [])
            self.assertEqual(empty["total"], 0)
            self.assertEqual(self.counts(), before)

        names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertIn("list_official_price_drafts", names)
        decl = next(item for item in chat_tools.DECLARATIONS if item["name"] == "list_official_price_drafts")
        self.assertEqual(decl["required"], ["provider_id", "model"])
        self.assertEqual(permissions.READ_TOOL_ACTIONS["list_official_price_drafts"], "config.read")
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat._tool_allowed(role, "list_official_price_drafts", {}), role)
        for role in ("org_admin", "org_member", "machine"):
            self.assertFalse(chat._tool_allowed(role, "list_official_price_drafts", {}), role)

        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "list_official_price_drafts",
            {
                "ok": True,
                "drafts": [
                    {
                        "draft_id": "deepseek-deepseek-flash",
                        "base_price": {"mode": "new", "entry_id": "deepseek-deepseek-flash"},
                        "rule": {"mode": "next_version", "entry_id": "deepseek-deepseek-flash-rule"},
                        "review_reasons": ["effective_from_missing"],
                        "unmodeled_terms": ["峰谷时段", "缓存写入"],
                        "source": {"label": "DeepSeek 官方定价页"},
                    }
                ],
            },
            "p",
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(blocks[0]["rows"][0][0], "deepseek-deepseek-flash")
        self.assertEqual(blocks[0]["rows"][0][1], "新建 deepseek-deepseek-flash")
        self.assertEqual(blocks[0]["rows"][0][2], "新版本 deepseek-deepseek-flash-rule")
        self.assertIn("effective_from_missing", blocks[0]["rows"][0][3])
        self.assertIn("未建模条款 2 条", blocks[0]["rows"][0][3])
        self.assertEqual(blocks[0]["rows"][0][4], "DeepSeek 官方定价页")

    def test_propose_prefill_with_draft_id_and_explicit_override(self):
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            proposed = chat_write.propose("price_publish", {"draft_id": "deepseek-deepseek-flash"})
            self.assertTrue(proposed["ok"], proposed)
            fields = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
            self.assertEqual(fields["id"], "deepseek-deepseek-flash")
            self.assertEqual(fields["provider_id"], "deepseek")
            self.assertEqual(fields["model"], "deepseek-flash")
            self.assertEqual(fields["currency"], "CNY")
            self.assertEqual(fields["input_price_micros"], "2000000")
            self.assertEqual(fields["output_price_micros"], "8000000")
            self.assertEqual(fields["cache_read_price_micros"], "40000")
            self.assertEqual(fields["cache_write_price_micros"], "")
            self.assertRegex(fields["effective_from"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertNotIn("draft_id", fields)
            self.assertNotIn("draft_id", proposed["prefill"])
            self.assertEqual(proposed["form"]["action"], "plan_price_publish")

            overridden = chat_write.propose(
                "price_publish",
                {
                    "draft_id": "deepseek-deepseek-flash",
                    "provider_id": "ds-prod",
                    "input_price_micros": "123456",
                    "effective_from": "2027-01-01T00:00:00+08:00",
                    "note": "按确认函",
                },
            )
            self.assertTrue(overridden["ok"], overridden)
            over = {field["name"]: field.get("value") for field in overridden["form"]["fields"]}
            self.assertEqual(over["provider_id"], "ds-prod")
            self.assertEqual(over["input_price_micros"], "123456")
            self.assertEqual(over["output_price_micros"], "8000000")
            self.assertEqual(over["effective_from"], "2027-01-01T00:00:00+08:00")
            self.assertEqual(over["note"], "按确认函")
            self.assertEqual(over["id"], "ds-prod-deepseek-flash")
            self.assertEqual(overridden["prefill"]["id"], "ds-prod-deepseek-flash")
            self.assertEqual(chat_write.validate_values("price_publish", overridden["prefill"]), [])

            rule = chat_write.propose("price_rule_publish", {"draft_id": "deepseek-deepseek-flash"})
            self.assertTrue(rule["ok"], rule)
            rule_fields = {field["name"]: field.get("value") for field in rule["form"]["fields"]}
            self.assertEqual(rule_fields["id"], "deepseek-deepseek-flash-rule")
            self.assertEqual(rule_fields["base_price_id"], "deepseek-deepseek-flash")
            self.assertEqual(rule_fields["pricing_model_type"], "rule_set")
            self.assertIn("include_base_price", rule_fields["rule_json"])
            self.assertIn("modifiers", rule_fields["rule_json"])
            self.assertTrue(any(f["name"] == "rule_json" and f.get("type") == "textarea" for f in rule["form"]["fields"]))
            # 草案没带生效期提示：按当前时刻自动填入生效起，直接通过校验，无需人工补
            self.assertRegex(rule["prefill"]["effective_from"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertEqual(chat_write.validate_values("price_rule_publish", rule["prefill"]), [])
            self.assertEqual(rule["form"]["action"], "plan_price_rule_publish")

            # 已有条目时：草案给出 next_version 目标编号与新费率，不被库里旧费率反向覆盖
            self.insert_price(input_price_micros=999999)
            self.insert_rule()
            again = chat_write.propose("price_publish", {"draft_id": "deepseek-deepseek-flash"})
            self.assertTrue(again["ok"], again)
            self.assertEqual(again["prefill"]["id"], "deepseek-deepseek-flash")
            self.assertEqual(again["prefill"]["input_price_micros"], "2000000")
            again_rule = chat_write.propose("price_rule_publish", {"draft_id": "deepseek-deepseek-flash"})
            self.assertTrue(again_rule["ok"], again_rule)
            self.assertEqual(again_rule["prefill"]["id"], "deepseek-deepseek-flash-rule")

            # 未知草案编号返回错误
            unknown = chat_write.propose("price_publish", {"draft_id": "no-such-draft"})
            self.assertFalse(unknown["ok"])
            self.assertIn("没有这个官方计价草案", unknown["error"])
            unknown_rule = chat_write.propose("price_rule_publish", {"draft_id": "no-such-draft"})
            self.assertFalse(unknown_rule["ok"])
            self.assertIn("没有这个官方计价草案", unknown_rule["error"])

            # 草案缺对应部分时拒绝并说明
            rule_only = custom_catalog(
                custom_entry(
                    draft_id="rule-only-draft",
                    model="rule-only-draft",
                    base_price=None,
                    unmodeled_terms=[],
                )
            )
            with mock.patch.object(pricing_templates, "load_template_catalog", return_value=rule_only):
                no_price = chat_write.propose("price_publish", {"draft_id": "rule-only-draft"})
                self.assertFalse(no_price["ok"])
                self.assertIn("没有基础价", no_price["error"])
                rule_ok = chat_write.propose("price_rule_publish", {"draft_id": "rule-only-draft"})
                self.assertTrue(rule_ok["ok"], rule_ok)
                self.assertEqual(rule_ok["prefill"]["id"], "deepseek-rule-only-draft-rule")
            price_only = custom_catalog(
                custom_entry(
                    draft_id="price-only-draft",
                    model="price-only-draft",
                    rule=None,
                    unmodeled_terms=[],
                )
            )
            with mock.patch.object(pricing_templates, "load_template_catalog", return_value=price_only):
                no_rule = chat_write.propose("price_rule_publish", {"draft_id": "price-only-draft"})
                self.assertFalse(no_rule["ok"])
                self.assertIn("没有计价规则", no_rule["error"])
                price_ok = chat_write.propose("price_publish", {"draft_id": "price-only-draft"})
                self.assertTrue(price_ok["ok"], price_ok)
                self.assertEqual(price_ok["prefill"]["id"], "deepseek-price-only-draft")

            # 不传 draft_id 行为不变：按 id 预填库里最新版本
            plain = chat_write.propose(
                "price_publish",
                {"id": "deepseek-deepseek-flash", "effective_from": "2027-01-01T00:00:00+08:00"},
            )
            self.assertTrue(plain["ok"], plain)
            self.assertEqual(plain["prefill"]["input_price_micros"], "999999")
            self.assertEqual(plain["prefill"]["effective_from"], "2027-01-01T00:00:00+08:00")


class TrackingProposalLinkTests(DraftTestBase):
    """V1.2 WP5E-2：官方计价草案优先采用待处理跟踪提案作为来源。"""

    def _insert_proposal(
        self,
        *,
        proposal_id,
        provider_id="deepseek",
        change_type="price",
        target_op="price.publish",
        title="DeepSeek 输入价格变化",
        payload=None,
        effective_from="2026-12-31T16:00:00Z",
        effective_to=None,
        evidence=None,
        updated_at="2026-12-18T08:00:00Z",
    ):
        stamp = "2026-12-18T08:00:00Z"
        payload = payload or {
            "summary": "上游价格调整",
            "proposed_fields": {},
            "requires_review": False,
            "logical_key_hint": None,
        }
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO tracking_proposals (id, provider_id, change_type, change_level, logical_key, title,"
            " status, target_op, payload_json, effective_from, effective_to, confidence, analysis_mode,"
            " analysis_model, prompt_version, merge_count, first_seen_at, last_seen_at, created_at, updated_at)"
            " VALUES (?, ?, ?, 'warning', ?, ?, 'pending', ?, ?, ?, ?, 0.9, 'llm', 'analyzer-model', 'tracking-v1',"
            " 1, ?, ?, ?, ?)",
            (
                proposal_id,
                provider_id,
                change_type,
                f"{change_type}|{provider_id}|{proposal_id}",
                title,
                target_op,
                json.dumps(payload, ensure_ascii=False),
                effective_from,
                effective_to,
                stamp,
                updated_at,
                stamp,
                updated_at,
            ),
        )
        for index, item in enumerate(evidence or []):
            conn.execute(
                "INSERT INTO tracking_proposal_evidence (proposal_id, snapshot_id, source_id, url, excerpt,"
                " observed_at, is_latest, created_at) VALUES (?, NULL, ?, ?, ?, ?, ?, ?)",
                (
                    proposal_id,
                    item.get("source_id", "price"),
                    item.get("url", "https://example.test/pricing"),
                    item["excerpt"],
                    item.get("observed_at", stamp),
                    1 if index == 0 else 0,
                    stamp,
                ),
            )
        conn.commit()
        conn.close()

    def _proposal_status(self, proposal_id):
        conn = sqlite3.connect(self.admin)
        try:
            return conn.execute(
                "SELECT status FROM tracking_proposals WHERE id = ?", (proposal_id,)
            ).fetchone()[0]
        finally:
            conn.close()

    def test_pending_price_proposal_preferred_over_template(self):
        self._insert_proposal(
            proposal_id="tp_price_1",
            payload={
                "summary": "DeepSeek 输入价格从 0.20 调整到 0.25",
                "proposed_fields": {"model": "deepseek-flash", "input_price_micros": "2500000"},
                "requires_review": False,
                "logical_key_hint": "deepseek-flash",
            },
            evidence=[
                {
                    "excerpt": "deepseek-flash $0.20 -> $0.25",
                    "url": "https://example.test/deepseek-pricing",
                    "observed_at": "2026-12-18T08:00:00Z",
                }
            ],
        )
        before = self.counts()
        result = self.resolve(now=1797400000.0)
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(result["drafts"]), 1, "同键不再另出模板草案")
        draft = result["drafts"][0]
        self.assertEqual(draft["draft_id"], "deepseek-deepseek-flash")
        self.assertEqual(draft["source"]["kind"], "tracking_proposal")
        self.assertEqual(draft["source"]["proposal_id"], "tp_price_1")
        self.assertIn("DeepSeek 输入价格变化", draft["source"]["label"])
        self.assertEqual(draft["source"]["url"], "https://example.test/deepseek-pricing")
        self.assertEqual(draft["source"]["captured_at"], "2026-12-18")
        self.assertEqual(draft["evidence"][0]["excerpt"], "deepseek-flash $0.20 -> $0.25")
        self.assertEqual(draft["evidence"][0]["observed_at"], "2026-12-18T08:00:00Z")
        price_fields = draft["base_price"]["fields"]
        self.assertEqual(price_fields["input_price_micros"], 2500000)
        self.assertEqual(price_fields["output_price_micros"], 8000000)
        self.assertEqual(price_fields["cache_read_price_micros"], 40000)
        self.assertEqual(price_fields["effective_from"], "2026-12-31T16:00:00Z")
        self.assertEqual(draft["rule"]["fields"]["effective_from"], "2026-12-31T16:00:00Z")
        self.assertIn("tracking_proposal_differs_from_template", draft["review_reasons"])
        self.assertTrue(draft["needs_review"])
        self.assertEqual(self._proposal_status("tp_price_1"), "pending", "解析不改提案状态")

    def test_proposal_same_values_has_no_conflict_and_requires_review_flag(self):
        self._insert_proposal(
            proposal_id="tp_same_1",
            payload={
                "summary": "核对一致",
                "proposed_fields": {
                    "model": "deepseek-flash",
                    "input_price_micros": 2000000,
                    "output_price_micros": 8000000,
                    "cache_read_price_micros": 40000,
                },
                "requires_review": False,
                "logical_key_hint": "deepseek-flash",
            },
            evidence=[{"excerpt": "deepseek-flash 价格未变"}],
        )
        draft = self.resolve(now=1797400000.0)["drafts"][0]
        self.assertEqual(draft["source"]["kind"], "tracking_proposal")
        self.assertEqual(draft["review_reasons"], [])
        self.assertTrue(draft["needs_review"])

        self._insert_proposal(
            proposal_id="tp_review_pro",
            payload={
                "summary": "新模型定价需人工核对",
                "proposed_fields": {"model": "deepseek-v4-pro", "input_price_micros": 9500000},
                "requires_review": True,
                "logical_key_hint": "deepseek-v4-pro",
            },
            effective_from=None,
            evidence=[{"excerpt": "deepseek-v4-pro 新价待确认"}],
        )
        pro = self.resolve(model="deepseek-v4-pro", now=1797400000.0)["drafts"][0]
        self.assertEqual(pro["source"]["kind"], "tracking_proposal")
        self.assertEqual(pro["source"]["proposal_id"], "tp_review_pro")
        self.assertEqual(pro["base_price"]["fields"]["input_price_micros"], 9500000)
        self.assertIsNone(pro["base_price"]["fields"]["effective_from"])
        self.assertIsNone(pro["rule"]["fields"]["effective_from"])
        self.assertIn("tracking_proposal_requires_review", pro["review_reasons"])
        self.assertIn("tracking_proposal_effective_from_missing", pro["review_reasons"])
        self.assertTrue(pro["needs_review"])

    def test_rule_proposal_overlays_rule_and_aligns_effective_from(self):
        self._insert_proposal(
            proposal_id="tp_rule_1",
            change_type="rule",
            target_op="price_rule.publish",
            title="DeepSeek 规则变化",
            payload={
                "summary": "规则不再包含基础价",
                "proposed_fields": {
                    "model": "deepseek-flash",
                    "pricing_model_type": "rule_set",
                    "rule_json": {"include_base_price": False},
                },
                "requires_review": False,
                "logical_key_hint": "deepseek-flash",
            },
            evidence=[{"excerpt": "规则说明变化"}],
        )
        draft = self.resolve(now=1797400000.0)["drafts"][0]
        self.assertEqual(len(self.resolve(now=1797400000.0)["drafts"]), 1)
        self.assertEqual(draft["source"]["kind"], "tracking_proposal")
        self.assertEqual(draft["source"]["proposal_id"], "tp_rule_1")
        self.assertEqual(draft["rule"]["fields"]["rule_json"], {"include_base_price": False})
        self.assertEqual(draft["base_price"]["fields"]["input_price_micros"], 2000000)
        self.assertEqual(draft["base_price"]["fields"]["effective_from"], "2026-12-31T16:00:00Z")
        self.assertEqual(draft["rule"]["fields"]["effective_from"], "2026-12-31T16:00:00Z")
        self.assertIn("tracking_proposal_differs_from_template", draft["review_reasons"])

    def test_standalone_proposal_without_template_and_lookup_by_id(self):
        self._insert_proposal(
            proposal_id="tp_v4_1",
            title="DeepSeek deepseek-v4 价格变化",
            payload={
                "summary": "新模型价格",
                "proposed_fields": {"model": "deepseek-v4", "id": "deepseek-v4", "input_price_micros": 250000},
                "requires_review": False,
                "logical_key_hint": "deepseek-v4",
            },
            effective_from="2027-02-01T00:00:00Z",
            evidence=[{"excerpt": "deepseek-v4 $0.25", "url": "https://example.test/v4"}],
        )
        result = self.resolve(model="deepseek-v4", now=1797400000.0)
        self.assertEqual(len(result["drafts"]), 1)
        draft = result["drafts"][0]
        self.assertEqual(draft["draft_id"], "tp_v4_1")
        self.assertEqual(draft["source"]["kind"], "tracking_proposal")
        self.assertEqual(draft["source"]["proposal_id"], "tp_v4_1")
        self.assertEqual(draft["base_price"]["mode"], "new")
        self.assertEqual(draft["base_price"]["entry_id"], "deepseek-v4")
        self.assertEqual(draft["base_price"]["fields"]["input_price_micros"], 250000)
        self.assertIsNone(draft["base_price"]["fields"]["output_price_micros"])
        self.assertEqual(draft["base_price"]["fields"]["effective_from"], "2027-02-01T00:00:00Z")
        self.assertIsNone(draft["rule"])
        self.assertEqual(draft["evidence"][0]["excerpt"], "deepseek-v4 $0.25")
        looked_up = pricing_drafts.resolve_draft_by_id(
            str(self.admin), str(self.registry), "tp_v4_1", now=1797400000.0
        )
        self.assertIsNotNone(looked_up)
        self.assertEqual(looked_up["draft_id"], "tp_v4_1")
        self.assertEqual(looked_up["source"]["proposal_id"], "tp_v4_1")
        # 模板草案编号仍按模板解析，不被其它模型的提案影响
        template_draft = pricing_drafts.resolve_draft_by_id(
            str(self.admin), str(self.registry), "deepseek-deepseek-flash", now=1797400000.0
        )
        self.assertEqual(template_draft["source"]["kind"], "official_template")

    def test_template_lookup_returns_proposal_source_when_attached(self):
        self._insert_proposal(
            proposal_id="tp_lookup_1",
            payload={
                "summary": "价格调整",
                "proposed_fields": {"model": "deepseek-flash", "input_price_micros": 2600000},
                "requires_review": False,
                "logical_key_hint": "deepseek-flash",
            },
            evidence=[{"excerpt": "deepseek-flash 涨价"}],
        )
        looked_up = pricing_drafts.resolve_draft_by_id(
            str(self.admin), str(self.registry), "deepseek-deepseek-flash", now=1797400000.0
        )
        self.assertIsNotNone(looked_up)
        self.assertEqual(looked_up["source"]["kind"], "tracking_proposal")
        self.assertEqual(looked_up["source"]["proposal_id"], "tp_lookup_1")
        self.assertEqual(looked_up["base_price"]["fields"]["input_price_micros"], 2600000)

    def test_chat_prefill_and_tool_carry_proposal_id(self):
        self._insert_proposal(
            proposal_id="tp_chat_1",
            payload={
                "summary": "DeepSeek 涨价",
                "proposed_fields": {"model": "deepseek-flash", "input_price_micros": 2500000},
                "requires_review": False,
                "logical_key_hint": "deepseek-flash",
            },
            evidence=[{"excerpt": "deepseek-flash 涨价"}],
        )
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(
            main, "REGISTRY_DB", str(self.registry)
        ):
            tool = chat_tools.dispatch(
                "list_official_price_drafts", {"provider_id": "deepseek", "model": "deepseek-flash"}
            )
            self.assertTrue(tool["ok"], tool)
            self.assertEqual(tool["drafts"][0]["source"]["proposal_id"], "tp_chat_1")
            self.assertEqual(tool["drafts"][0]["evidence"][0]["excerpt"], "deepseek-flash 涨价")
            proposed = chat_write.propose("price_publish", {"draft_id": "deepseek-deepseek-flash"})
            self.assertTrue(proposed["ok"], proposed)
            self.assertEqual(proposed["prefill"].get("proposal_id"), "tp_chat_1")
            self.assertEqual(proposed["defaults"].get("proposal_id"), "tp_chat_1")
            self.assertNotIn("proposal_id", [item["name"] for item in proposed["form"]["fields"]])
            self.assertEqual(chat_write.validate_values("price_publish", proposed["prefill"]), [])
            self.assertEqual(proposed["prefill"]["input_price_micros"], "2500000")

    def test_missing_tracking_tables_fall_back_to_template(self):
        before = self.counts()
        with mock.patch.object(
            tracking_store,
            "pending_price_proposals",
            side_effect=tracking_store.TrackingNotReady("没有跟踪表"),
        ):
            result = self.resolve(now=1797400000.0)
        self.assertEqual(self.counts(), before)
        self.assertEqual(result["drafts"][0]["source"]["kind"], "official_template")
        self.assertEqual(result["drafts"][0]["review_reasons"], [])


if __name__ == "__main__":
    unittest.main()
