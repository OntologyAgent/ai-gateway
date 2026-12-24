"""V1.2 WP2：平台费与 BYOK 费 provider_fee.publish、只读接口、求值与试算测试。"""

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
from server.pricing import service as pricing
from server.pricing import fees as pricing_fees
from server.pricing import simulate as pricing_simulate
from server.auth.store import AuthStore
from server.auth.permissions import (
    action_for_op,
    classify_route,
)


BASE = {
    "id": "or-model-price", "version": 1, "provider_id": "openrouter", "model": "openrouter-model",
    "native_format": "openai_chat", "currency": "USD",
    "input_price_micros": 300000, "output_price_micros": 1200000,
    "cache_read_price_micros": 6000, "cache_write_price_micros": None,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
    "note": None, "created_at": "2026-01-01T00:00:00Z", "change_id": "chg-base",
}


def fee_op(**overrides):
    op = {
        "op": "provider_fee.publish", "id": "or-card-fee",
        "provider_id": "openrouter", "name": "OpenRouter 标准卡平台费",
        "fee_type": "platform_fee", "basis": "topup_amount", "currency": "USD",
        "charge_to": "on_top", "stack_group": "openrouter-topup",
        "condition_json": {"payment_method": "card"},
        "effect_json": {"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"},
        "effective_from": "2026-12-01T08:00:00+08:00", "note": "官方平台费",
    }
    op.update(overrides)
    return op


def byok_op(**overrides):
    op = fee_op(
        id="or-byok-fee", name="OpenRouter BYOK 费",
        fee_type="byok_fee", basis="byok_cost", charge_to="credit_balance",
        stack_group=None, condition_json={"byok": True},
        effect_json={"percentage": "5", "waiver_micros": 25_000_000_000, "period": "month"},
    )
    op.update(overrides)
    return op


class FeeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self.tmp.name) / "reg.db"
        self.admin = Path(self.tmp.name) / "admin.db"
        conn = sqlite3.connect(self.registry)
        conn.execute("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)")
        conn.execute("INSERT INTO providers VALUES ('openrouter', 'OpenRouter', 'OPENROUTER_API_KEY', 1)")
        conn.execute("INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1)")
        conn.commit()
        conn.close()
        AuthStore(self.admin).initialize()
        self.insert_price(BASE)
        self.insert_price({
            **BASE, "id": "ds-flash", "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "input_price_micros": 300000, "output_price_micros": 1200000,
            "cache_read_price_micros": 6000, "cache_write_price_micros": None,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def insert_price(self, row):
        conn = sqlite3.connect(self.admin)
        conn.execute(
            f"INSERT INTO model_prices ({', '.join(pricing.PRICE_COLUMNS)}) VALUES ({','.join('?' for _ in pricing.PRICE_COLUMNS)})",
            tuple(row.get(col) for col in pricing.PRICE_COLUMNS),
        )
        conn.commit()
        conn.close()

    def apply(self, ops, change_id="c_fee_1", reason="平台费测试"):
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry))

    def counts(self):
        conn = sqlite3.connect(self.admin)
        try:
            return {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("model_prices", "price_rules", "provider_fees", "pricing_changes")
            }
        finally:
            conn.close()


class FeePublishTests(FeeTestBase):
    def test_publish_openrouter_fees_versioning_history_and_audit(self):
        ops = [
            fee_op(),
            fee_op(id="or-crypto-fee", name="OpenRouter 加密充值平台费",
                    condition_json={"payment_method": "crypto"}, effect_json={"percentage": "5"}),
            fee_op(id="or-business-fee", name="OpenRouter 商业账户平台费",
                    condition_json={"account_tier": "business"}, effect_json={"percentage": "8"}),
            byok_op(),
        ]
        code, report, detail = pricing.plan_price_change(
            ops, "c_fee_1", str(self.admin), str(self.registry)
        )
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        self.assertFalse(report["reload_required"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "provider_fee.publish")
        self.assertEqual(change["id"], "or-card-fee@v1")
        after = change["after"]
        self.assertEqual(after["version"], 1)
        self.assertEqual(after["effective_from"], "2026-12-01T00:00:00Z")
        self.assertEqual(after["condition_json"], {"payment_method": "card"})
        self.assertEqual(after["effect_json"], {"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"})
        self.assertEqual(after["charge_to"], "on_top")
        self.assertEqual(after["stack_group"], "openrouter-topup")

        before = self.counts()
        code, report, detail = self.apply(ops)
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        after_counts = self.counts()
        self.assertEqual(after_counts["provider_fees"], before["provider_fees"] + 4)
        self.assertEqual(after_counts["pricing_changes"], before["pricing_changes"] + 1)

        rows = pricing.list_provider_fees(str(self.admin), str(self.registry), now=1797400000.0)
        self.assertEqual([row["id"] for row in rows], ["or-business-fee", "or-byok-fee", "or-card-fee", "or-crypto-fee"])
        card = next(row for row in rows if row["id"] == "or-card-fee")
        self.assertEqual(card["provider_name"], "OpenRouter")
        self.assertEqual(card["state"], "active")
        self.assertEqual(card["condition_json"], {"payment_method": "card"})
        self.assertEqual(card["effect_json"]["percentage"], "5.5")
        byok = next(row for row in rows if row["id"] == "or-byok-fee")
        self.assertEqual(byok["fee_type"], "byok_fee")
        self.assertEqual(byok["basis"], "byok_cost")
        self.assertEqual(byok["charge_to"], "credit_balance")
        self.assertEqual(byok["effect_json"]["waiver_micros"], 25_000_000_000)
        self.assertEqual(byok["effect_json"]["period"], "month")

        self.assertEqual(len(pricing.list_provider_fees(str(self.admin), str(self.registry), id_filter="or-card-fee")), 1)
        self.assertEqual(len(pricing.list_provider_fees(str(self.admin), str(self.registry), provider_id_filter="openrouter")), 4)
        self.assertEqual(len(pricing.list_provider_fees(str(self.admin), str(self.registry), provider_id_filter="")), 0)
        self.assertEqual([row["id"] for row in pricing.list_provider_fees(str(self.admin), str(self.registry), fee_type_filter="byok_fee")], ["or-byok-fee"])
        self.assertEqual(len(pricing.list_provider_fees(str(self.admin), str(self.registry), limit=2)), 2)

        detail_v1 = pricing.get_provider_fee(str(self.admin), str(self.registry), "or-card-fee", now=1797400000.0)
        assert detail_v1 is not None
        self.assertEqual(detail_v1["version"], 1)
        self.assertEqual(detail_v1["state"], "active")
        self.assertIsNone(pricing.get_provider_fee(str(self.admin), str(self.registry), "or-card-fee", version=99))
        self.assertIsNone(pricing.get_provider_fee(str(self.admin), str(self.registry), "no-such-fee"))
        self.assertEqual(pricing.list_provider_fee_versions(str(self.admin), str(self.registry), "no-such-fee"), [])

        # v2 更新百分比：自动关闭 v1
        code, report, detail = self.apply(
            [fee_op(effective_from="2027-01-01T00:00:00Z", effect_json={"percentage": "6"})],
            change_id="c_fee_2", reason="平台费调价",
        )
        self.assertEqual(code, 0, detail)
        assert report is not None
        after2 = report["changes"][0]["after"]
        self.assertEqual(after2["version"], 2)
        self.assertEqual(after2["closed_previous_version"], 1)
        self.assertEqual(after2["closed_previous_effective_to"], "2027-01-01T00:00:00Z")

        at_2027 = 1819756800.0
        history = pricing.list_provider_fee_versions(str(self.admin), str(self.registry), "or-card-fee", now=at_2027)
        self.assertEqual([item["version"] for item in history], [2, 1])
        self.assertEqual([item["state"] for item in history], ["active", "expired"])
        self.assertEqual(history[1]["effective_to"], "2027-01-01T00:00:00Z")
        self.assertEqual(history[1]["effect_json"], {"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"})
        self.assertEqual(history[0]["effect_json"], {"percentage": "6"})
        default_detail = pricing.get_provider_fee(str(self.admin), str(self.registry), "or-card-fee", now=at_2027)
        assert default_detail is not None
        self.assertEqual(default_detail["version"], 2)
        old_detail = pricing.get_provider_fee(str(self.admin), str(self.registry), "or-card-fee", version=1, now=at_2027)
        assert old_detail is not None
        self.assertEqual(old_detail["state"], "expired")

        changes = pricing.pricing_changes(str(self.admin), limit=10)
        self.assertTrue(changes[0]["changes"][0]["after"]["version"] == 2)
        first_audit = next(row for row in changes if row["reason"] == "平台费测试")
        self.assertEqual(first_audit["category"], "price")
        self.assertEqual(first_audit["result"], "applied")
        self.assertEqual(first_audit["ops"][0]["op"], "provider_fee.publish")

    def test_publish_validation_and_version_conflicts(self):
        self.assertEqual(self.apply([fee_op()], change_id="c_seed")[0], 0)
        code, report, detail = self.apply(
            [fee_op(effective_from="2027-01-01T00:00:00Z", effective_to="2027-12-01T00:00:00Z")],
            change_id="c_v2",
        )
        self.assertEqual(code, 0, detail)
        bad_cases = [
            (fee_op(effective_from="2027-01-01T00:00:00Z"), "不能早于或等于最近版本"),
            (fee_op(effective_from="2027-06-01T00:00:00Z"), "重叠"),
            (fee_op(effective_from="2028-01-01T00:00:00Z", provider_id="deepseek"), "建好后不可修改"),
            (fee_op(effective_from="2028-01-01T00:00:00Z", fee_type="byok_fee"), "建好后不可修改"),
            (fee_op(effective_from="2028-01-01T00:00:00Z", basis="monthly_subtotal"), "建好后不可修改"),
            (fee_op(effective_from="2028-01-01T00:00:00Z", currency="CNY"), "建好后不可修改"),
            (fee_op(effective_from="2028-01-01T00:00:00Z", effective_to="2028-01-01T00:00:00Z"), "生效止必须晚于生效起"),
            (fee_op(effective_from="bad-time"), "生效起时间不合法"),
            (fee_op(effective_from="2028-01-01T00:00:00Z", effective_to="bad-end"), "生效止时间不合法"),
            (fee_op(id="Bad Id"), "费用条目编号非法"),
            (fee_op(id="ok-id", provider_id="Bad Provider"), "服务商编号非法"),
            (fee_op(id="ok-id", name=""), "费用名称不能为空"),
            (fee_op(id="ok-id", name="x" * 129), "费用名称最长"),
            (fee_op(id="ok-id", name="bad\nname"), "费用名称里不能有控制字符"),
            (fee_op(id="ok-id", fee_type="bogus"), "费用类型(fee_type)非法"),
            (fee_op(id="ok-id", basis="bogus"), "费用基数(basis)非法"),
            (fee_op(id="ok-id", currency="EUR"), "币种不支持"),
            (fee_op(id="ok-id", charge_to="bogus"), "收费方式(charge_to)非法"),
            (fee_op(id="ok-id", stack_group="Bad Group"), "分组编号(stack_group)非法"),
            (fee_op(id="ok-id", provider_id="no-such-provider"), "服务商不存在"),
            (fee_op(id="ok-id", condition_json={"unknown": 1}), "condition_json 有未知字段"),
            (fee_op(id="ok-id", condition_json={"payment_method": "bogus"}), "condition_json.payment_method"),
            (fee_op(id="ok-id", condition_json={"byok": "yes"}), "condition_json.byok 必须是布尔值"),
            (fee_op(id="ok-id", condition_json={"min_monthly_cost_micros": 2, "max_monthly_cost_micros": 2}), "必须大于"),
            (fee_op(id="ok-id", condition_json={"min_monthly_cost_micros": -1}), "超出范围"),
            (fee_op(id="ok-id", effect_json={}), "至少需要 percentage 或 fixed_micros"),
            (fee_op(id="ok-id", effect_json={"percentage": "120"}), "0 到 100"),
            (fee_op(id="ok-id", effect_json={"percentage": "abc"}), "百分比"),
            (fee_op(id="ok-id", effect_json={"fixed_micros": -1}), "超出范围"),
            (fee_op(id="ok-id", effect_json={"percentage": "1", "minimum_micros": 10, "maximum_micros": 5}), "不能小于"),
            (fee_op(id="ok-id", effect_json={"percentage": "1", "period": "week"}), "effect_json.period"),
            (fee_op(id="ok-id", effect_json={"percentage": "1", "unknown": 1}), "effect_json 有未知字段"),
            (fee_op(id="ok-id", note="x" * 257), "备注最长"),
        ]
        for index, (op, fragment) in enumerate(bad_cases):
            with self.subTest(index=index, fragment=fragment):
                code, report, detail = pricing.plan_price_change(
                    [op], f"c_bad_{index}", str(self.admin), str(self.registry)
                )
                if report is None:
                    self.fail(f"{fragment} 应返回报告：{detail}")
                self.assertFalse(report["ok"], report)
                self.assertIn(fragment, "；".join(report["errors"]))

    def test_shape_errors_and_duplicate_in_document(self):
        doc_cases = [
            ("未知字段", fee_op(extra=1)),
            ("未知操作", {"op": "provider_fee.delete", "id": "x"}),
            ("缺少字符串字段：name", fee_op(name=None)),
            ("condition_json 必须是 JSON 对象", fee_op(condition_json=["x"])),
            ("effect_json 必须是 JSON 对象", fee_op(effect_json=["x"])),
            ("字段 note 必须是字符串", fee_op(note=123)),
        ]
        for fragment, op in doc_cases:
            with self.subTest(fragment=fragment):
                code, report, detail = pricing.plan_price_change(
                    [op], "c_doc", str(self.admin), str(self.registry)
                )
                self.assertEqual(code, 2)
                self.assertIsNone(report)
                self.assertIn(fragment, detail or "")
        code, report, detail = pricing.plan_price_change(
            [fee_op(), fee_op(effective_from="2027-01-01T00:00:00Z")],
            "c_dup", str(self.admin), str(self.registry),
        )
        self.assertEqual(code, 2)
        assert report is not None
        self.assertFalse(report["ok"])
        self.assertTrue(any("只能发布一次" in item for item in report["errors"]), report["errors"])

    def test_mixed_price_rule_fee_document_and_price_only_guard(self):
        self.assertEqual(self.apply([fee_op()], change_id="c_mix0")[0], 0)
        new_price = {
            "op": "price.publish", "id": "mix-price", "provider_id": "openrouter",
            "model": "mix-model", "native_format": "openai_chat", "currency": "USD",
            "input_price_micros": 100000, "output_price_micros": 200000,
            "cache_read_price_micros": 10000, "effective_from": "2026-12-01T00:00:00Z",
        }
        new_rule = {
            "op": "price_rule.publish", "id": "mix-rule", "provider_id": "openrouter",
            "model": "mix-model", "native_format": "openai_chat", "currency": "USD",
            "effective_from": "2026-12-01T00:00:00Z", "base_price_id": "mix-price",
            "pricing_model_type": "rule_set", "rule_json": {"include_base_price": True},
        }
        new_fee = fee_op(id="mix-fee", provider_id="openrouter", name="混合文档平台费",
                         condition_json={}, effect_json={"percentage": "1"})
        code, report, detail = self.apply([new_price, new_rule, new_fee], change_id="c_mix")
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertEqual([c["op"] for c in report["changes"]], ["price.publish", "price_rule.publish", "provider_fee.publish"])
        self.assertEqual(len(pricing.list_provider_fees(str(self.admin), str(self.registry), id_filter="mix-fee")), 1)
        self.assertTrue(pricing.has_price_ops([{"op": "provider_fee.publish"}]))
        self.assertTrue(pricing.is_price_only_ops([{"op": "provider_fee.publish"}, {"op": "price.publish"}]))
        self.assertFalse(pricing.is_price_only_ops([{"op": "provider_fee.publish"}, {"op": "provider.upsert"}]))

    def test_read_guards_corrupt_json_and_permissions(self):
        missing_admin = Path(self.tmp.name) / "missing.db"
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_provider_fees(str(missing_admin), str(self.registry))
        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_provider_fees(str(empty), str(self.registry))
        # 缺 provider_fees 表：读取 503、计划准备拒绝
        no_table = Path(self.tmp.name) / "no-fee-table.db"
        AuthStore(no_table).initialize()
        conn = sqlite3.connect(no_table)
        conn.execute("DROP TABLE provider_fees")
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_provider_fees(str(no_table), str(self.registry))
        code, report, detail = pricing.plan_price_change(
            [fee_op()], "c_no_table", str(no_table), str(self.registry)
        )
        self.assertEqual(code, 4)
        self.assertIsNone(report)
        self.assertIn("provider_fees", detail or "")
        # 坏 JSON 读取失败关闭
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO provider_fees (id, version, provider_id, name, fee_type, basis, currency,"
            " effective_from, effective_to, condition_json, effect_json, charge_to, stack_group, note, created_at, change_id)"
            " VALUES ('broken', 1, '', '坏数据', 'platform_fee', 'topup_amount', 'USD',"
            " '2026-01-01T00:00:00Z', NULL, '{bad', '{}', 'on_top', NULL, NULL, '2026-01-01T00:00:00Z', 'chg')"
        )
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_provider_fees(str(self.admin), str(self.registry))

        self.assertEqual(action_for_op("provider_fee.publish"), "price.write")
        self.assertEqual(classify_route("GET", "/api/pricing/fees"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/fees/or-card-fee"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/fees/or-card-fee/versions"), ("action", "config.read"))
        self.assertIsNone(classify_route("POST", "/api/pricing/fees"))
        report = {"changes": [{"op": "provider_fee.publish"}]}
        impact = main._estimate_impact(report)
        self.assertTrue(impact["available"])
        self.assertEqual(impact["model_groups"], [])


class FeeEvaluationTests(unittest.TestCase):
    card_fee = {
        "condition_json": {"payment_method": "card"},
        "effect_json": {"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"},
        "charge_to": "on_top",
    }
    byok_fee = {
        "condition_json": {"byok": True},
        "effect_json": {"percentage": "5", "waiver_micros": 25_000_000_000, "period": "month"},
        "charge_to": "credit_balance",
    }

    def evaluate(self, fee, basis, context=None, ts="2026-12-16T12:00:00Z", prior=0):
        return pricing_fees.evaluate_provider_fee(
            fee, basis_micros=basis, context=context, event_time=ts, prior_period_basis_micros=prior
        )

    def test_percentage_minimum_zero_and_fixed(self):
        # $10 充值的 5.5% = $0.55 低于最低 $0.80 → 收 $0.80
        low = self.evaluate(self.card_fee, 10_000_000, {"payment_method": "card"})
        self.assertTrue(low["matched"])
        self.assertEqual(low["fee_micros"], 800000)
        self.assertEqual(low["effective_basis_micros"], 10_000_000)
        self.assertEqual(low["charge_to"], "on_top")
        self.assertTrue(any(step.get("step") == "minimum" and step.get("applied") is True for step in low["trace"]))
        # $100 充值 → $5.50
        high = self.evaluate(self.card_fee, 100_000_000, {"payment_method": "card"})
        self.assertEqual(high["fee_micros"], 5_500_000)
        # 基数为 0 不收最低额
        zero = self.evaluate(
            {"condition_json": {}, "effect_json": {"percentage": "5.5", "minimum_micros": 800000}, "charge_to": "on_top"},
            0, {},
        )
        self.assertEqual(zero["fee_micros"], 0)
        # 固定费
        fixed = self.evaluate(
            {"condition_json": {}, "effect_json": {"fixed_micros": 250000}, "charge_to": "credit_balance"}, 0, {},
        )
        self.assertEqual(fixed["fee_micros"], 250000)
        # 上限
        capped = self.evaluate(
            {"condition_json": {}, "effect_json": {"percentage": "10", "maximum_micros": 500000}, "charge_to": "on_top"},
            100_000_000, {},
        )
        self.assertEqual(capped["fee_micros"], 500000)
        # 四舍五入 half-up：10 × 5% = 0.5 → 1
        half = self.evaluate(
            {"condition_json": {}, "effect_json": {"percentage": "5"}, "charge_to": "on_top"}, 10, {},
        )
        self.assertEqual(half["fee_micros"], 1)

    def test_condition_results_and_missing_context(self):
        crypto = {"condition_json": {"payment_method": ["crypto", "invoice"]}, "effect_json": {"percentage": "5"}, "charge_to": "on_top"}
        hit = self.evaluate(crypto, 100_000_000, {"payment_method": "crypto"})
        self.assertTrue(hit["matched"])
        self.assertEqual(hit["fee_micros"], 5_000_000)
        miss = self.evaluate(crypto, 100_000_000, {"payment_method": "card"})
        self.assertFalse(miss["matched"])
        self.assertEqual(miss["fee_micros"], 0)
        self.assertFalse(miss["condition_results"][0]["met"])
        missing = self.evaluate(self.card_fee, 100_000_000, {})
        self.assertFalse(missing["matched"])
        self.assertEqual(missing["condition_results"][0]["actual"], None)
        biz = {"condition_json": {"account_tier": "business", "min_monthly_cost_micros": 1000, "max_monthly_cost_micros": 5000}, "effect_json": {"percentage": "8"}, "charge_to": "on_top"}
        ok = self.evaluate(biz, 100_000_000, {"account_tier": "business", "monthly_cost_micros": 1000})
        self.assertTrue(ok["matched"])
        self.assertEqual(ok["fee_micros"], 8_000_000)
        self.assertFalse(self.evaluate(biz, 100_000_000, {"account_tier": "business", "monthly_cost_micros": 5000})["matched"])
        self.assertFalse(self.evaluate(biz, 100_000_000, {"account_tier": "business", "monthly_cost_micros": 999})["matched"])
        self.assertFalse(self.evaluate(biz, 100_000_000, {"account_tier": "standard", "monthly_cost_micros": 2000})["matched"])

    def test_byok_monthly_waiver_and_period_boundaries(self):
        under = self.evaluate(self.byok_fee, 20_000_000_000, {"byok": True})
        self.assertTrue(under["matched"])
        self.assertEqual(under["fee_micros"], 0)
        self.assertEqual(under["waiver_applied_micros"], 20_000_000_000)
        over = self.evaluate(self.byok_fee, 30_000_000_000, {"byok": True})
        self.assertEqual(over["fee_micros"], 250_000_000)
        self.assertEqual(over["effective_basis_micros"], 5_000_000_000)
        self.assertEqual(over["period"], "month")
        self.assertEqual(over["period_key"], "2026-12")
        self.assertEqual(over["charge_to"], "credit_balance")
        # 跨月边界：12 月两次累计免额，1 月重置
        batch = pricing_fees.evaluate_fee_batch(
            self.byok_fee,
            [
                {"ts": "2026-12-20T00:00:00Z", "basis_micros": 20_000_000_000},
                {"ts": "2026-12-31T23:59:59Z", "basis_micros": 10_000_000_000},
                {"ts": "2027-01-01T00:00:00Z", "basis_micros": 20_000_000_000},
                {"ts": "2027-01-10T00:00:00Z", "basis_micros": 30_000_000_000},
            ],
            context={"byok": True},
        )
        events = batch["events"]
        self.assertEqual([event["period_key"] for event in events], ["2026-12", "2026-12", "2027-01", "2027-01"])
        self.assertEqual([event["fee_micros"] for event in events], [0, 250_000_000, 0, 1_250_000_000])
        self.assertEqual(batch["total_fee_micros"], 1_500_000_000)
        self.assertEqual(pricing_fees.fee_period_key("2026-12-16T12:00:00Z", "day"), "2026-12-16")
        self.assertEqual(pricing_fees.fee_period_key("2026-12-16T12:00:00Z", "year"), "2026")
        self.assertEqual(pricing_fees.fee_period_key("2026-12-16T12:00:00Z", "one_time"), "all")

    def test_stack_group_and_duplicate_fee_selection(self):
        fees = [
            {"id": "f-a", "version": 2, "condition_json": {}, "stack_group": "topup"},
            {"id": "f-b", "version": 1, "condition_json": {"payment_method": "card"}, "stack_group": "topup"},
            {"id": "f-c", "version": 1, "condition_json": {}, "stack_group": None},
            {"id": "f-a", "version": 1, "condition_json": {}, "stack_group": "topup"},
        ]
        selected = pricing_fees.select_applicable_fees(fees)
        ids = [item["id"] for item in selected["selected"]]
        self.assertEqual(sorted(ids), ["f-b", "f-c"])
        reasons = {(item["id"], item["reason"]) for item in selected["excluded"]}
        self.assertIn(("f-a", "duplicate_fee_id"), reasons)
        self.assertIn(("f-a", "stack_group_conflict"), reasons)

    def test_condition_and_effect_validators(self):
        self.assertEqual(pricing_fees.validate_condition({}), [])
        self.assertEqual(pricing_fees.validate_condition({"payment_method": ["card", "crypto"], "byok": True}), [])
        self.assertTrue(pricing_fees.validate_condition({"payment_method": []}))
        self.assertTrue(pricing_fees.validate_condition({"payment_method": ["card", "card"]}))
        self.assertTrue(pricing_fees.validate_condition({"min_monthly_cost_micros": "1"}))
        self.assertTrue(pricing_fees.validate_condition({"max_monthly_cost_micros": 5, "min_monthly_cost_micros": 5}))
        self.assertEqual(pricing_fees.validate_effect({"percentage": 5.5}), [])
        self.assertEqual(pricing_fees.validate_effect({"fixed_micros": 100}), [])
        self.assertTrue(pricing_fees.validate_effect({"percentage": "5", "minimum_micros": 10, "maximum_micros": 5}))
        self.assertTrue(pricing_fees.validate_effect({"percentage": 5, "period": "week"}))
        with self.assertRaises(ValueError):
            pricing_fees.evaluate_provider_fee(self.card_fee, basis_micros=-1, context={}, event_time="2026-12-16T00:00:00Z")


class FeeSimulateTests(FeeTestBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.apply([fee_op(), byok_op(), fee_op(
            id="generic-list-fee", provider_id="", name="按刊例成本 10%", basis="list_cost", condition_json={},
            effect_json={"percentage": "10", "period": "one_time"}, stack_group=None,
        ), fee_op(
            id="or-cny-fee", name="人民币平台费", currency="CNY", condition_json={},
            effect_json={"percentage": "5"}, stack_group=None,
        )], change_id="c_sim_fees")[0], 0)

    def simulate(self, body):
        return pricing_simulate.simulate(str(self.admin), str(self.registry), body)

    def test_simulate_platform_fee_minimum_conditions_and_trace(self):
        before = self.counts()
        low = self.simulate({
            "provider_id": "openrouter", "model": "openrouter-model", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "fee_id": "or-card-fee", "fee_basis_micros": 10_000_000,
            "context": {"payment_method": "card"},
        })
        self.assertEqual(self.counts(), before)
        fee = low["fee"]
        self.assertEqual(fee["id"], "or-card-fee")
        self.assertEqual(fee["version"], 1)
        self.assertEqual(fee["status"], "priced")
        self.assertTrue(fee["matched"])
        self.assertTrue(fee["condition_met"])
        self.assertEqual(fee["basis_micros"], 10_000_000)
        self.assertEqual(fee["waiver_applied_micros"], 0)
        self.assertEqual(fee["effective_basis_micros"], 10_000_000)
        self.assertEqual(fee["fee_micros"], 800000)
        self.assertEqual(fee["charge_to"], "on_top")
        self.assertEqual(fee["period"], "one_time")
        self.assertEqual(fee["period_key"], "all")
        self.assertEqual(fee["stack_group"], "openrouter-topup")
        steps = [item["step"] for item in fee["explanation"]]
        for expected in ("condition", "waiver", "percentage", "minimum", "charge_to"):
            self.assertIn(expected, steps)
        self.assertTrue(fee["condition_results"][0]["met"])

        high = self.simulate({
            "provider_id": "openrouter", "model": "openrouter-model", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "fee_id": "or-card-fee", "fee_basis_micros": 100_000_000,
            "context": {"payment_method": "card"},
        })
        self.assertEqual(high["fee"]["fee_micros"], 5_500_000)

        miss = self.simulate({
            "provider_id": "openrouter", "model": "openrouter-model", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "fee_id": "or-card-fee", "fee_basis_micros": 100_000_000,
            "context": {"payment_method": "crypto"},
        })
        self.assertFalse(miss["fee"]["matched"])
        self.assertEqual(miss["fee"]["fee_micros"], 0)
        self.assertFalse(miss["fee"]["condition_results"][0]["met"])


    def test_simulate_byok_waiver_list_cost_basis_and_errors(self):
        byok = self.simulate({
            "provider_id": "openrouter", "model": "openrouter-model", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "fee_id": "or-byok-fee", "fee_basis_micros": 30_000_000_000,
            "context": {"byok": True},
        })
        fee = byok["fee"]
        self.assertEqual(fee["fee_micros"], 250_000_000)
        self.assertEqual(fee["waiver_applied_micros"], 25_000_000_000)
        self.assertEqual(fee["effective_basis_micros"], 5_000_000_000)
        self.assertEqual(fee["charge_to"], "credit_balance")
        self.assertEqual(fee["period"], "month")
        self.assertEqual(fee["period_key"], "2026-12")

        # 通用费用（provider_id 为空）+ list_cost：未给 fee_basis_micros 时取本次计价 total_micros
        derived = self.simulate({
            "provider_id": "deepseek", "model": "deepseek-flash", "native_format": "anthropic_messages",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "fee_id": "generic-list-fee",
        })
        self.assertEqual(derived["status"], "priced")
        self.assertEqual(derived["total_micros"], 300)
        self.assertEqual(derived["fee"]["basis_micros"], 300)
        self.assertEqual(derived["fee"]["fee_micros"], 30)
        # 本次计价未计价时：费用保持 unpriced（不按 0）
        unpriced = self.simulate({
            "provider_id": "deepseek", "model": "no-such-model", "native_format": "anthropic_messages",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "fee_id": "generic-list-fee",
        })
        self.assertEqual(unpriced["status"], "unpriced")
        self.assertEqual(unpriced["fee"]["status"], "unpriced")
        self.assertIsNone(unpriced["fee"]["fee_micros"])

    def test_simulate_fee_errors_and_missing_table(self):
        def expect_error(body, code, fragment=None, status=None):
            with self.assertRaises(pricing_simulate.SimulateError) as ctx:
                self.simulate(body)
            self.assertEqual(ctx.exception.code, code, ctx.exception.detail)
            if fragment:
                self.assertIn(fragment, ctx.exception.detail)
            if status is not None:
                self.assertEqual(ctx.exception.status, status)

        base = {
            "provider_id": "openrouter", "model": "openrouter-model", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
        }
        expect_error({**base, "fee_id": "or-card-fee"}, "invalid_simulate_request", "fee_basis_micros")
        expect_error({**base, "fee_id": "no-such-fee", "fee_basis_micros": 1}, "pricing_fee_not_found", "找不到平台费", 422)
        expect_error({**base, "fee_version": 1, "fee_basis_micros": 1}, "invalid_simulate_request", "fee_version")
        expect_error({**base, "fee_basis_micros": 1}, "invalid_simulate_request", "fee_id")
        expect_error({**base, "fee_id": "or-card-fee", "fee_basis_micros": -1}, "invalid_simulate_request", "fee_basis_micros")
        expect_error({**base, "fee_id": "or-card-fee", "fee_basis_micros": 1, "fee_version": 0}, "invalid_simulate_request", "fee_version")
        expect_error({
            "provider_id": "deepseek", "model": "deepseek-flash", "native_format": "anthropic_messages",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "fee_id": "or-card-fee", "fee_basis_micros": 100_000_000,
        }, "pricing_fee_scope_mismatch", "平台费适用范围", 422)
        expect_error({
            **base, "currency": "USD", "fee_id": "or-cny-fee", "fee_basis_micros": 100_000_000,
        }, "pricing_currency_mismatch", "平台费币种", 422)
        # fee_version 选旧版本
        v1 = self.simulate({**base, "fee_id": "or-card-fee", "fee_version": 1, "fee_basis_micros": 100_000_000, "context": {"payment_method": "card"}})
        self.assertEqual(v1["fee"]["version"], 1)
        self.assertEqual(v1["fee"]["fee_micros"], 5_500_000)
        # 缺表
        no_table = Path(self.tmp.name) / "no-fee.db"
        AuthStore(no_table).initialize()
        conn = sqlite3.connect(no_table)
        conn.execute("DROP TABLE provider_fees")
        conn.commit()
        conn.close()
        with self.assertRaises(pricing_simulate.SimulateError) as ctx:
            pricing_simulate.simulate(str(no_table), str(self.registry), {
                **base, "fee_id": "or-card-fee", "fee_basis_micros": 100_000_000,
            })
        self.assertEqual(ctx.exception.code, "pricing_not_ready")
        self.assertEqual(ctx.exception.status, 503)


class FeeToolTests(FeeTestBase):
    def test_tool_declared_permissions_and_a2ui_table(self):
        self.assertIn("list_provider_fees", [item["name"] for item in chat_tools.DECLARATIONS])
        self.assertEqual(chat_tools.dispatch("list_provider_fees", {})["ok"], False)  # 未接管理库
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat._tool_allowed(role, "list_provider_fees", {}), role)
        for role in ("platform_admin", "cost_admin"):
            self.assertTrue(chat._tool_allowed(role, "propose_provider_fee_publish", {}), role)
        for role in ("ops", "internal_readonly"):
            self.assertFalse(chat._tool_allowed(role, "propose_provider_fee_publish", {}), role)
            denied = chat.run_tool("propose_provider_fee_publish", {"id": "or-card-fee"}, role=role)
            self.assertFalse(denied.get("ok"))
            self.assertIn("没有该工具权限", denied.get("error", ""))
        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "list_provider_fees",
            {
                "ok": True,
                "fees": [
                    {
                        "id": "or-card-fee", "version": 1, "provider_id": "openrouter",
                        "provider_name": "OpenRouter", "name": "标准卡平台费",
                        "fee_type": "platform_fee", "basis": "topup_amount", "currency": "USD",
                        "charge_to": "on_top",
                        "condition_json": {"payment_method": "card"},
                        "effect_json": {"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"},
                        "effective_from": "2026-12-01T00:00:00Z", "effective_to": None, "state": "active",
                    }
                ],
            },
            "p",
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(blocks[0]["title"], "平台费与 BYOK 费")
        self.assertEqual(blocks[0]["rows"][0][0], "or-card-fee")
        self.assertIn("平台费", blocks[0]["rows"][0][2])
        self.assertIn("5.5%", blocks[0]["rows"][0][5])
        self.assertIn("最低 800000", blocks[0]["rows"][0][5])
        self.assertEqual(blocks[0]["rows"][0][-1], "生效中")

    def test_form_prefill_validation_and_tool_listing(self):
        fields = [field["name"] for field in chat_write.form_spec("provider_fee_publish", {})["fields"]]
        self.assertEqual(
            fields,
            ["id", "provider_id", "name", "fee_type", "basis", "currency", "charge_to",
             "stack_group", "condition_json", "effect_json", "effective_from", "effective_to", "note"],
        )
        base = {
            "id": "or-card-fee", "provider_id": "openrouter", "name": "标准卡平台费",
            "fee_type": "platform_fee", "basis": "topup_amount", "currency": "USD",
            "charge_to": "on_top", "stack_group": "openrouter-topup",
            "condition_json": '{"payment_method": "card"}',
            "effect_json": '{"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"}',
            "effective_from": "2026-12-01T00:00:00Z", "effective_to": "", "note": "官方",
        }
        self.assertEqual(chat_write.validate_values("provider_fee_publish", base), [])
        for key, value in [
            ("id", "Bad Id"),
            ("provider_id", "Bad Provider"),
            ("stack_group", "Bad Group"),
            ("condition_json", "{bad"),
            ("condition_json", '{"payment_method": "bogus"}'),
            ("effect_json", "{bad"),
            ("effect_json", "{}"),
            ("effect_json", '{"percentage": "120"}'),
            ("effective_from", "bad-time"),
            ("effective_to", "bad-end"),
            ("note", "x" * 257),
        ]:
            bad = dict(base)
            bad[key] = value
            self.assertNotEqual(chat_write.validate_values("provider_fee_publish", bad), [], (key, value))

        self.assertEqual(self.apply([fee_op(), byok_op()], change_id="c_tool")[0], 0)
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            result = chat_tools.dispatch("list_provider_fees", {"fee_type": "byok_fee"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["total"], 1)
            row = result["fees"][0]
            self.assertEqual(row["id"], "or-byok-fee")
            self.assertEqual(row["provider_name"], "OpenRouter")
            self.assertEqual(row["state"], "active")
            self.assertEqual(row["condition_json"], {"byok": True})
            self.assertEqual(row["effect_json"]["period"], "month")
            self.assertEqual(chat_tools.dispatch("list_provider_fees", {"id": "no-such-fee"})["total"], 0)

            proposed = chat_write.propose("provider_fee_publish", {
                "id": "new-fee", "name": "新平台费", "fee_type": "platform_fee",
                "basis": "topup_amount", "charge_to": "on_top",
                "effective_from": "2027-01-01T00:00:00+08:00",
            })
            self.assertTrue(proposed["ok"], proposed)
            prefills = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
            self.assertEqual(prefills["fee_type"], "platform_fee")
            self.assertEqual(prefills["currency"], "USD")
            self.assertEqual(prefills["condition_json"], "{}")
            self.assertIn("percentage", prefills["effect_json"])
            self.assertEqual(proposed["form"]["action"], "plan_provider_fee_publish")
            with_proposal = chat_write.propose("provider_fee_publish", {
                "id": "new-fee", "name": "新平台费", "fee_type": "platform_fee",
                "basis": "topup_amount", "charge_to": "on_top",
                "effective_from": "2027-01-01T00:00:00+08:00",
                "proposal_id": "tp_fee_1",
            })
            self.assertTrue(with_proposal["ok"], with_proposal)
            self.assertEqual(with_proposal["defaults"].get("proposal_id"), "tp_fee_1")
            self.assertNotIn("proposal_id", [f["name"] for f in with_proposal["form"]["fields"]])

            existing = chat_write.propose("provider_fee_publish", {"id": "or-card-fee", "effective_from": "2027-01-01T00:00:00Z"})
            self.assertTrue(existing["ok"], existing)
            existing_prefills = {field["name"]: field.get("value") for field in existing["form"]["fields"]}
            self.assertEqual(existing_prefills["name"], "OpenRouter 标准卡平台费")
            self.assertEqual(existing_prefills["provider_id"], "openrouter")
            self.assertEqual(existing_prefills["charge_to"], "on_top")
            self.assertIn('"payment_method": "card"', existing_prefills["condition_json"])
            self.assertIn('"percentage": "5.5"', existing_prefills["effect_json"])
            self.assertIn("minimum_micros", existing_prefills["effect_json"])
            self.assertIn("textarea", [f.get("type") for f in proposed["form"]["fields"] if f["name"] == "effect_json"])


if __name__ == "__main__":
    unittest.main()
