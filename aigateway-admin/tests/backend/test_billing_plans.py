"""V1.2 WP4：订阅套餐 billing_plan.publish、持有 billing_plan_holding.upsert、只读接口、纯函数与试算测试。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from server import main
from server.pricing import billing_plans as billing_plans
from server.chat import routes as chat
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.pricing import service as pricing
from server.pricing import simulate as pricing_simulate
from server.auth.store import AuthStore
from server.auth.permissions import (
    action_for_op,
    classify_route,
)


def ts(iso: str) -> float:
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


BASE_PRICE = {
    "id": "glm-5-price", "version": 1, "provider_id": "zhipu", "model": "glm-5",
    "native_format": "openai_chat", "currency": "CNY",
    "input_price_micros": 2000000, "output_price_micros": 8000000,
    "cache_read_price_micros": 500000, "cache_write_price_micros": None,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
    "note": None, "created_at": "2026-01-01T00:00:00Z", "change_id": "chg-base",
}


def plan_op(**overrides):
    op = {
        "op": "billing_plan.publish",
        "id": "glm-coding-lite",
        "provider_id": "zhipu",
        "product_line": "glm_coding",
        "name": "GLM Coding Plan Lite",
        "tier": "lite",
        "currency": "CNY",
        "price_json": {
            "cycle": "month", "price_micros": 94000000,
            "term_prices": {"quarter": 225600000, "year": 733000000},
        },
        "quotas_json": {
            "pools": [
                {"id": "5h", "credits": 2000, "window": "5h", "reset": "rolling", "shared": True},
                {"id": "week", "credits": 10000, "window": "week", "reset": "first_use", "shared": True},
            ]
        },
        "credit_charge_json": {"mode": "coefficient", "coefficient_cel": "1.0", "off_peak_percent": "50"},
        "rate_limits_json": {"allowed_models": ["glm-5"], "allowed_tools": ["search"], "seats": 1, "requests_per_5h": 100},
        "overage_json": {"mode": "wait", "wait_for": "5h"},
        "eligibility_json": {"key_isolation": "shared"},
        "effective_from": "2026-12-01T00:00:00Z",
        "note": "GLM Coding Lite",
    }
    op.update(overrides)
    return op


def glm_team_op(**overrides):
    return plan_op(
        id="glm-coding-team", name="GLM Coding Plan Team", tier="team",
        quotas_json={
            "pools": [
                {"id": "5h", "credits": 15000, "window": "5h", "reset": "rolling"},
                {"id": "week", "credits": 66000, "window": "week", "reset": "first_use"},
            ],
            "model_groups": [{"id": "glm-coding", "models": ["glm-5", "glm-5.3"], "pools": ["5h", "week"]}],
        },
        rate_limits_json={"allowed_models": ["glm-5"], "seats": 5, "max_members": 10},
        overage_json={"mode": "api_pricing", "discount_percent": "90"},
        eligibility_json={"key_isolation": "shared"},
        note="GLM Coding Team",
        **overrides,
    )


def kimi_op(tier="plus", **overrides):
    prices = {"plus": 19000000, "pro": 39000000, "max": 79000000, "ultra": 159000000}
    credits = {"plus": 20000, "pro": 40000, "max": 80000, "ultra": 160000}
    return plan_op(
        id="kimi-code-" + tier, provider_id="moonshot", product_line="kimi_code",
        name="Kimi Code " + tier.capitalize(), tier=tier, currency="USD",
        price_json={
            "cycle": "month", "price_micros": prices[tier],
            "term_prices": {"year": prices[tier] * 12},
        },
        quotas_json={"pools": [{"id": "monthly", "credits": credits[tier], "window": "month", "reset": "billing_cycle", "shared": True}]},
        credit_charge_json={"mode": "coefficient", "coefficient": "1", "unconfirmed": True},
        rate_limits_json={"allowed_models": ["kimi-k2"]},
        overage_json={"mode": "credit_pack", "credit_packs_allowed": True},
        eligibility_json={"key_isolation": "shared"},
        effective_from="2026-12-01T00:00:00Z",
        note="Kimi Code " + tier,
        **overrides,
    )


def minimax_op(tier="go", **overrides):
    credits = {"go": 5000, "explore": 15000, "build": 40000, "scale": 100000}
    pools = [{"id": "week", "credits": credits[tier], "window": "week", "reset": "first_use", "carry_over": False, "shared": True}]
    model_groups = None
    if tier in ("go", "explore", "build"):
        pools.insert(0, {"id": "5h", "credits": credits[tier] // 3, "window": "5h", "reset": "rolling"})
        model_groups = [{"id": "m-plan", "models": ["MiniMax-M4", "MiniMax-M3"], "pools": ["5h", "week"]}]
    quotas = {"pools": pools}
    if model_groups:
        quotas["model_groups"] = model_groups
    return plan_op(
        id="minimax-m-plan-" + tier, provider_id="minimax", product_line="minimax_m_plan",
        name="MiniMax M Plan " + tier.capitalize(), tier=tier, currency="USD",
        price_json={"cycle": "year", "price_micros": 100000000 * (len(tier) + 1), "buy_get": {"buy_months": 10, "get_months": 12}},
        quotas_json=quotas,
        credit_charge_json={"mode": "api_price"},
        rate_limits_json={"allowed_models": ["MiniMax-M4"]},
        overage_json={"mode": "wait", "wait_for": "week"},
        eligibility_json={"key_isolation": "isolated"},
        effective_from="2026-12-01T00:00:00Z",
        note="MiniMax " + tier,
        **overrides,
    )


def holding_op(**overrides):
    op = {
        "op": "billing_plan_holding.upsert",
        "id": "hold-glm-1",
        "provider_id": "zhipu",
        "plan_id": "glm-coding-lite",
        "plan_version": 1,
        "provider_account_ref": "acct-1",
        "starts_at": "2026-12-01T00:00:00Z",
        "ends_at": "2027-01-01T00:00:00Z",
        "paid_amount_micros": 94000000,
        "auto_renew": False,
        "status": "active",
        "note": "购买 Lite",
    }
    op.update(overrides)
    return op


class PlanTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self.tmp.name) / "reg.db"
        self.admin = Path(self.tmp.name) / "admin.db"
        conn = sqlite3.connect(self.registry)
        conn.execute("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)")
        conn.executemany(
            "INSERT INTO providers VALUES (?, ?, ?, 1)",
            [
                ("zhipu", "智谱 GLM", "ZHIPU_API_KEY"),
                ("moonshot", "Kimi", "MOONSHOT_API_KEY"),
                ("minimax", "MiniMax", "MINIMAX_API_KEY"),
                ("deepseek", "DeepSeek", "DEEPSEEK_API_KEY"),
            ],
        )
        conn.commit()
        conn.close()
        AuthStore(self.admin).initialize()
        self.insert_price(BASE_PRICE)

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

    def apply(self, ops, change_id="c_plan_1", reason="套餐测试"):
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry))

    def counts(self):
        conn = sqlite3.connect(self.admin)
        try:
            return {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("billing_plans", "billing_plan_holdings", "pricing_changes")
            }
        finally:
            conn.close()

    def seed_plans(self):
        code, report, detail = self.apply([
            plan_op(),
            glm_team_op(),
            kimi_op("plus"),
            minimax_op("go"),
        ], change_id="c_seed_plans")
        self.assertEqual(code, 0, detail)
        self.assertTrue(report["ok"])


class PlanPublishTests(PlanTestBase):
    def test_publish_catalog_versioning_read_and_audit(self):
        ops = [
            kimi_op("plus"), kimi_op("pro"), kimi_op("max"), kimi_op("ultra"),
            plan_op(), glm_team_op(),
            minimax_op("go"), minimax_op("explore"), minimax_op("build"), minimax_op("scale"),
        ]
        code, report, detail = pricing.plan_price_change(ops, "c_plan_1", str(self.admin), str(self.registry))
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        self.assertFalse(report["reload_required"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "billing_plan.publish")
        self.assertEqual(change["id"], "kimi-code-plus@v1")
        after = change["after"]
        self.assertEqual(after["tier"], "plus")
        self.assertEqual(after["product_line"], "kimi_code")
        self.assertEqual(after["price_json"]["price_micros"], 19000000)
        self.assertEqual(after["quotas_json"]["pools"][0]["credits"], 20000)
        self.assertEqual(after["overage_json"]["credit_packs_allowed"], True)

        before = self.counts()
        code, report, detail = self.apply(ops)
        self.assertEqual(code, 0, detail)
        after_counts = self.counts()
        self.assertEqual(after_counts["billing_plans"], before["billing_plans"] + 10)
        self.assertEqual(after_counts["pricing_changes"], before["pricing_changes"] + 1)

        rows = pricing.list_billing_plans(str(self.admin), str(self.registry), now=ts("2026-12-16T00:00:00Z"))
        self.assertEqual(len(rows), 10)
        self.assertEqual([row["id"] for row in rows][:5], ["glm-coding-lite", "glm-coding-team", "kimi-code-max", "kimi-code-plus", "kimi-code-pro"])
        glm_row = next(row for row in rows if row["id"] == "glm-coding-lite")
        self.assertEqual(glm_row["provider_name"], "智谱 GLM")
        self.assertEqual(glm_row["state"], "active")
        self.assertEqual(glm_row["credit_charge_json"], {"mode": "coefficient", "coefficient_cel": "1.0", "off_peak_percent": "50"})
        team_row = next(row for row in rows if row["id"] == "glm-coding-team")
        self.assertEqual(team_row["rate_limits_json"]["max_members"], 10)
        self.assertEqual(team_row["overage_json"], {"mode": "api_pricing", "discount_percent": "90"})
        scale_row = next(row for row in rows if row["id"] == "minimax-m-plan-scale")
        self.assertEqual(scale_row["eligibility_json"], {"key_isolation": "isolated"})
        self.assertEqual([pool["id"] for pool in scale_row["quotas_json"]["pools"]], ["week"])
        self.assertEqual(scale_row["price_json"]["buy_get"], {"buy_months": 10, "get_months": 12})
        go_row = next(row for row in rows if row["id"] == "minimax-m-plan-go")
        self.assertEqual(go_row["quotas_json"]["model_groups"][0]["pools"], ["5h", "week"])

        self.assertEqual(len(pricing.list_billing_plans(str(self.admin), str(self.registry), id_filter="glm-coding-lite")), 1)
        self.assertEqual(len(pricing.list_billing_plans(str(self.admin), str(self.registry), provider_id_filter="moonshot")), 4)
        self.assertEqual(len(pricing.list_billing_plans(str(self.admin), str(self.registry), product_line_filter="minimax_m_plan")), 4)
        self.assertEqual(len(pricing.list_billing_plans(str(self.admin), str(self.registry), limit=2)), 2)

        detail_plan = pricing.get_billing_plan(str(self.admin), str(self.registry), "glm-coding-lite", now=ts("2026-12-16T00:00:00Z"))
        assert detail_plan is not None
        self.assertEqual(detail_plan["version"], 1)
        self.assertEqual(detail_plan["state"], "active")
        self.assertIsNone(pricing.get_billing_plan(str(self.admin), str(self.registry), "glm-coding-lite", version=99))
        self.assertIsNone(pricing.get_billing_plan(str(self.admin), str(self.registry), "no-such-plan"))
        self.assertEqual(pricing.list_billing_plan_versions(str(self.admin), str(self.registry), "no-such-plan"), [])

        code, report, detail = self.apply([
            plan_op(effective_from="2027-01-01T00:00:00Z", price_json={"cycle": "month", "price_micros": 99000000}, note="调价"),
        ], change_id="c_plan_2", reason="套餐调价")
        self.assertEqual(code, 0, detail)
        assert report is not None
        after2 = report["changes"][0]["after"]
        self.assertEqual(after2["version"], 2)
        self.assertEqual(after2["closed_previous_version"], 1)
        self.assertEqual(after2["closed_previous_effective_to"], "2027-01-01T00:00:00Z")
        at_2027 = ts("2027-02-01T00:00:00Z")
        history = pricing.list_billing_plan_versions(str(self.admin), str(self.registry), "glm-coding-lite", now=at_2027)
        self.assertEqual([item["version"] for item in history], [2, 1])
        self.assertEqual([item["state"] for item in history], ["active", "expired"])
        self.assertEqual(history[1]["effective_to"], "2027-01-01T00:00:00Z")
        self.assertEqual(history[1]["price_json"]["price_micros"], 94000000)
        self.assertEqual(history[0]["price_json"]["price_micros"], 99000000)
        default_detail = pricing.get_billing_plan(str(self.admin), str(self.registry), "glm-coding-lite", now=at_2027)
        assert default_detail is not None
        self.assertEqual(default_detail["version"], 2)

        changes = pricing.pricing_changes(str(self.admin), limit=10)
        seed_audit = next(row for row in changes if row["reason"] == "套餐测试")
        self.assertEqual(seed_audit["category"], "price")
        self.assertEqual(seed_audit["result"], "applied")
        self.assertEqual(seed_audit["ops"][0]["op"], "billing_plan.publish")
        self.assertEqual(action_for_op("billing_plan.publish"), "price.write")
        self.assertEqual(action_for_op("billing_plan_holding.upsert"), "price.write")
        self.assertEqual(
            main._sensitive_ops([{"op": "billing_plan.publish"}, {"op": "billing_plan_holding.upsert"}]),
            ["billing_plan.publish", "billing_plan_holding.upsert"],
        )
        impact = main._estimate_impact({"changes": [{"op": "billing_plan.publish"}, {"op": "billing_plan_holding.upsert"}]})
        self.assertTrue(impact["available"])
        self.assertEqual(impact["model_groups"], [])

    def test_publish_validation_and_conflicts(self):
        self.seed_plans()
        code, report, detail = self.apply([
            plan_op(effective_from="2027-01-01T00:00:00Z", effective_to="2027-12-01T00:00:00Z"),
        ], change_id="c_v2")
        self.assertEqual(code, 0, detail)
        bad_cases = [
            (plan_op(effective_from="2027-01-01T00:00:00Z"), "不能早于或等于最近版本"),
            (plan_op(effective_from="2027-06-01T00:00:00Z"), "重叠"),
            (plan_op(effective_from="2028-01-01T00:00:00Z", provider_id="deepseek"), "建好后不可修改"),
            (plan_op(effective_from="2028-01-01T00:00:00Z", product_line="other_line"), "建好后不可修改"),
            (plan_op(effective_from="2028-01-01T00:00:00Z", currency="USD"), "建好后不可修改"),
            (plan_op(effective_from="bad-time"), "生效起时间不合法"),
            (plan_op(effective_from="2028-01-01T00:00:00Z", effective_to="2028-01-01T00:00:00Z"), "生效止必须晚于生效起"),
            (plan_op(id="Bad Id"), "套餐编号非法"),
            (plan_op(id="ok-id", provider_id="Bad Provider"), "服务商编号非法"),
            (plan_op(id="ok-id", product_line="Bad Line"), "产品线(product_line)非法"),
            (plan_op(id="ok-id", name=""), "套餐名称不能为空"),
            (plan_op(id="ok-id", name="x" * 129), "套餐名称最长"),
            (plan_op(id="ok-id", tier="x" * 129), "档位(tier)最长"),
            (plan_op(id="ok-id", currency="EUR"), "币种不支持"),
            (plan_op(id="ok-id", provider_id="no-such-provider"), "服务商不存在"),
            (plan_op(id="ok-id", price_json={"bad": 1}), "price_json：有未知字段"),
            (plan_op(id="ok-id", price_json={"price_micros": -1}), "price_json.price_micros 超出范围"),
            (plan_op(id="ok-id", price_json={"price_micros": 1, "buy_get": {"buy_months": 12, "get_months": 8}}), "get_months 不能小于 buy_months"),
            (plan_op(id="ok-id", quotas_json={"pools": []}), "quotas_json.pools 必须是非空数组"),
            (plan_op(id="ok-id", quotas_json={"pools": [{"id": "a", "credits": 1, "window": "5h"}, {"id": "a", "credits": 1, "window": "5h"}]}), "id 重复"),
            (plan_op(id="ok-id", quotas_json={"pools": [{"id": "a", "credits": 1, "window": "5h"}], "model_groups": [{"id": "g", "models": ["m"], "pools": ["missing"]}]}), "引用了不存在的池"),
            (plan_op(id="ok-id", quotas_json={"pools": [{"id": "a", "credits": 1, "window": "bogus"}]}), "window 只能是"),
            (plan_op(id="ok-id", credit_charge_json={"mode": "bogus"}), "credit_charge_json.mode 只能是"),
            (plan_op(id="ok-id", credit_charge_json={"mode": "per_call"}), "per_call 模式下必填"),
            (plan_op(id="ok-id", credit_charge_json={"mode": "coefficient", "coefficient_cel": "1 +"}), "编译失败"),
            (plan_op(id="ok-id", rate_limits_json={"allowed_models": ["m", "m"]}), "重复"),
            (plan_op(id="ok-id", rate_limits_json={"seats": 0}), "seats 必须是"),
            (plan_op(id="ok-id", overage_json={"mode": "bogus"}), "overage_json.mode 只能是"),
            (plan_op(id="ok-id", overage_json={"mode": "wait", "wait_for": "year"}), "wait_for 只能是"),
            (plan_op(id="ok-id", eligibility_json={"key_isolation": "bogus"}), "eligibility_json.key_isolation 只能是"),
            (plan_op(id="ok-id", note="x" * 257), "备注最长"),
        ]
        for index, (op, fragment) in enumerate(bad_cases):
            with self.subTest(index=index, fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], f"c_bad_{index}", str(self.admin), str(self.registry))
                if report is None:
                    self.fail(f"{fragment} 应返回报告：{detail}")
                self.assertFalse(report["ok"], report)
                self.assertIn(fragment, "；".join(report["errors"]))
        doc_cases = [
            ("未知字段", plan_op(id="ok-id", extra=1)),
            ("未知操作", {"op": "billing_plan.delete", "id": "x"}),
            ("缺少字符串字段：name", plan_op(id="ok-id", name=None)),
            ("quotas_json 必须是 JSON 对象", plan_op(id="ok-id", quotas_json=["x"])),
            ("字段 note 必须是字符串", plan_op(id="ok-id", note=123)),
        ]
        for fragment, op in doc_cases:
            with self.subTest(fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], "c_doc", str(self.admin), str(self.registry))
                self.assertEqual(code, 2)
                self.assertIsNone(report)
                self.assertIn(fragment, detail or "")
        code, report, detail = pricing.plan_price_change([plan_op(), plan_op()], "c_dup", str(self.admin), str(self.registry))
        self.assertEqual(code, 2)
        assert report is not None
        self.assertTrue(any("只能发布一次" in item for item in report["errors"]))

    def test_mixed_document_and_missing_tables(self):
        price = {
            "op": "price.publish", "id": "mix-price", "provider_id": "deepseek",
            "model": "mix-model", "native_format": "openai_chat", "currency": "USD",
            "input_price_micros": 100000, "output_price_micros": 200000,
            "cache_read_price_micros": 10000, "effective_from": "2026-12-01T00:00:00Z",
        }
        code, report, detail = self.apply([price, plan_op()], change_id="c_mix")
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertEqual([c["op"] for c in report["changes"]], ["price.publish", "billing_plan.publish"])
        self.assertTrue(pricing.has_price_ops([{"op": "billing_plan.publish"}]))
        self.assertTrue(pricing.is_price_only_ops([{"op": "billing_plan.publish"}, {"op": "billing_plan_holding.upsert"}]))
        self.assertFalse(pricing.is_price_only_ops([{"op": "billing_plan.publish"}, {"op": "provider.upsert"}]))

        missing_admin = Path(self.tmp.name) / "missing.db"
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_billing_plans(str(missing_admin), str(self.registry))
        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_billing_plan_holdings(str(empty), str(self.registry))
        for table in ("billing_plans", "billing_plan_holdings"):
            broken = Path(self.tmp.name) / f"no-{table}.db"
            AuthStore(broken).initialize()
            conn = sqlite3.connect(broken)
            conn.execute(f"DROP TABLE {table}")
            conn.commit()
            conn.close()
            if table == "billing_plans":
                with self.assertRaises(pricing.PricingNotReady):
                    pricing.list_billing_plans(str(broken), str(self.registry))
                code, report, detail = pricing.plan_price_change([plan_op()], "c_no_p", str(broken), str(self.registry))
                self.assertEqual(code, 4)
                self.assertIn("billing_plans", detail or "")
            else:
                with self.assertRaises(pricing.PricingNotReady):
                    pricing.list_billing_plan_holdings(str(broken), str(self.registry))
                code, report, detail = pricing.plan_price_change([holding_op()], "c_no_h", str(broken), str(self.registry))
                self.assertEqual(code, 4)
                self.assertIn("billing_plan_holdings", detail or "")

    def test_corrupt_plan_json_fails_closed(self):
        self.seed_plans()
        conn = sqlite3.connect(self.admin)
        conn.execute("UPDATE billing_plans SET quotas_json = '{bad' WHERE id = 'glm-coding-lite'")
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_billing_plans(str(self.admin), str(self.registry))


class PlanHoldingTests(PlanTestBase):
    def test_holding_upsert_lifecycle_and_read(self):
        self.seed_plans()
        code, report, detail = pricing.plan_price_change([holding_op()], "c_hold_1", str(self.admin), str(self.registry))
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "billing_plan_holding.upsert")
        self.assertEqual(change["before"], None)
        self.assertEqual(change["after"]["plan_name"], "GLM Coding Plan Lite")
        self.assertEqual(change["after"]["currency"], "CNY")
        self.assertEqual(change["after"]["auto_renew"], False)

        before = self.counts()
        code, report, detail = self.apply([holding_op()], change_id="c_hold_1", reason="持有测试")
        self.assertEqual(code, 0, detail)
        after_counts = self.counts()
        self.assertEqual(after_counts["billing_plan_holdings"], before["billing_plan_holdings"] + 1)
        self.assertEqual(after_counts["pricing_changes"], before["pricing_changes"] + 1)

        active_at = ts("2026-12-16T00:00:00Z")
        row = pricing.get_billing_plan_holding(str(self.admin), str(self.registry), "hold-glm-1", now=active_at)
        assert row is not None
        self.assertEqual(row["effective_state"], "active")
        self.assertEqual(row["plan_tier"], "lite")
        self.assertEqual(row["product_line"], "glm_coding")
        self.assertIsNone(pricing.get_billing_plan_holding(str(self.admin), str(self.registry), "no-such-hold"))
        rows = pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), now=active_at)
        self.assertEqual([item["id"] for item in rows], ["hold-glm-1"])
        self.assertEqual(len(pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), provider_id_filter="moonshot", now=active_at)), 0)
        self.assertEqual(len(pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), plan_id_filter="glm-coding-lite", now=active_at)), 1)
        self.assertEqual(len(pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), state_filter="active", now=active_at)), 1)
        self.assertEqual(len(pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), state_filter="scheduled", now=active_at)), 0)
        self.assertEqual(pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), now=ts("2026-11-01T00:00:00Z"))[0]["effective_state"], "scheduled")
        self.assertEqual(pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), now=ts("2027-02-01T00:00:00Z"))[0]["effective_state"], "expired")

        # 允许改的字段：账号引用 / 结束时间 / 支付金额 / 自动续费 / 状态 / 备注
        code, report, detail = self.apply([
            holding_op(provider_account_ref="acct-2", ends_at="2027-02-01T00:00:00Z", paid_amount_micros=98000000, auto_renew=True, status="active", note="续费"),
        ], change_id="c_hold_2", reason="持有续费")
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertEqual(report["changes"][0]["before"]["note"], "购买 Lite")
        self.assertEqual(report["changes"][0]["after"]["note"], "续费")
        self.assertEqual(report["changes"][0]["after"]["auto_renew"], True)
        self.assertEqual(len(pricing.list_billing_plan_holdings(str(self.admin), str(self.registry), now=ts("2027-01-15T00:00:00Z"))), 1)
        code, report, detail = self.apply([holding_op(status="cancelled")], change_id="c_hold_3", reason="取消持有")
        self.assertEqual(code, 0, detail)
        cancelled = pricing.get_billing_plan_holding(str(self.admin), str(self.registry), "hold-glm-1", now=active_at)
        assert cancelled is not None
        self.assertEqual(cancelled["effective_state"], "cancelled")
        self.assertEqual(cancelled["status"], "cancelled")

        bad_cases = [
            (holding_op(id="Bad Id"), "持有实例编号非法"),
            (holding_op(id="ok-hold", provider_id=""), "服务商编号(provider_id)必填"),
            (holding_op(id="ok-hold", provider_id="Bad Provider"), "服务商编号非法"),
            (holding_op(id="ok-hold", provider_id="no-such-provider"), "服务商不存在"),
            (holding_op(id="ok-hold", plan_id="no-such-plan"), "套餐条目不存在"),
            (holding_op(id="ok-hold", plan_version=99), "套餐条目不存在"),
            (holding_op(id="ok-hold", provider_id="deepseek", plan_id="glm-coding-lite"), "不一致"),
            (holding_op(id="ok-hold", starts_at="bad-time"), "开始时间不合法"),
            (holding_op(id="ok-hold", starts_at="2026-12-01T00:00:00Z", ends_at="2026-12-01T00:00:00Z"), "结束时间必须晚于开始时间"),
            (holding_op(id="ok-hold", paid_amount_micros=-1), "支付金额(paid_amount_micros)"),
            (holding_op(id="ok-hold", status="bogus"), "持有状态(status) 只能是"),
            (holding_op(id="ok-hold", provider_account_ref="x" * 129), "服务商账号引用"),
            (holding_op(id="ok-hold", plan_version=0), "套餐版本(plan_version) 必须是正整数"),
            (holding_op(id="ok-hold", note="x" * 257), "备注最长"),
        ]
        for index, (op, fragment) in enumerate(bad_cases):
            with self.subTest(index=index, fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], f"c_hbad_{index}", str(self.admin), str(self.registry))
                if report is None:
                    self.fail(f"{fragment} 应返回报告：{detail}")
                self.assertFalse(report["ok"], report)
                self.assertIn(fragment, "；".join(report["errors"]))
        for fragment, op in [
            ("未知字段", holding_op(id="ok-hold", extra=1)),
            ("缺少字符串字段：plan_id", holding_op(id="ok-hold", plan_id=None)),
            ("plan_version 必须是整数", holding_op(id="ok-hold", plan_version="1")),
            ("auto_renew 必须是布尔值", holding_op(id="ok-hold", auto_renew="yes")),
            ("paid_amount_micros 必须是整数", holding_op(id="ok-hold", paid_amount_micros="10")),
        ]:
            with self.subTest(fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], "c_hdoc", str(self.admin), str(self.registry))
                self.assertEqual(code, 2)
                self.assertIsNone(report)
                self.assertIn(fragment, detail or "")

        # 已有持有实例不可改服务商 / 套餐条目 / 套餐版本 / 开始时间
        code, report, detail = self.apply([
            plan_op(effective_from="2027-01-01T00:00:00Z", price_json={"cycle": "month", "price_micros": 99000000}),
        ], change_id="c_hold_v2", reason="套餐 v2 供持有不可变测试")
        self.assertEqual(code, 0, detail)
        for index, overrides in enumerate([
            {"provider_id": "deepseek"},
            {"plan_id": "glm-coding-team"},
            {"plan_version": 2},
            {"starts_at": "2026-12-02T00:00:00Z"},
        ]):
            with self.subTest(immutable=index):
                code, report, detail = pricing.plan_price_change(
                    [holding_op(**overrides)], f"c_imm_{index}", str(self.admin), str(self.registry)
                )
                assert report is not None
                self.assertFalse(report["ok"], report)
                self.assertIn("建好后不可修改", "；".join(report["errors"]))


class PlanPureTests(unittest.TestCase):
    def test_quote_plan_and_pools(self):
        price = {
            "cycle": "month", "price_micros": 94000000,
            "term_prices": {"quarter": 225600000, "year": 733000000},
            "buy_get": {"buy_months": 10, "get_months": 12},
        }
        month = billing_plans.quote_plan(price, term="month")
        self.assertEqual(month["payable_micros"], 94000000)
        self.assertEqual((month["charged_months"], month["granted_months"]), (1, 1))
        quarter = billing_plans.quote_plan(price, term="quarter")
        self.assertEqual(quarter["payable_micros"], 225600000)
        self.assertEqual(quarter["months"], 3)
        year = billing_plans.quote_plan(price, term="year")
        self.assertEqual(year["payable_micros"], 733000000)
        self.assertEqual((year["charged_months"], year["granted_months"]), (10, 12))
        self.assertTrue(year["has_buy_get"])
        with self.assertRaises(ValueError):
            billing_plans.quote_plan({"cycle": "month", "price_micros": 1}, term="year")
        with self.assertRaises(ValueError):
            billing_plans.quote_plan(price, term="bogus")

        quotas = {
            "pools": [
                {"id": "5h", "credits": 100, "window": "5h"},
                {"id": "week", "credits": 500, "window": "week"},
                {"id": "month", "credits": 2000, "window": "month"},
            ],
            "model_groups": [
                {"id": "monthly-only", "models": ["m-month"], "pools": ["month"]},
                {"id": "all", "models": ["*"], "pools": ["5h", "week"]},
            ],
        }
        self.assertEqual([p["id"] for p in billing_plans.select_quota_pools(quotas, "m-month")], ["month"])
        self.assertEqual([p["id"] for p in billing_plans.select_quota_pools(quotas, "other")], ["5h", "week"])
        self.assertEqual([p["id"] for p in billing_plans.select_quota_pools({"pools": quotas["pools"]}, "anything")], ["5h", "week", "month"])
        no_hit = {"pools": quotas["pools"], "model_groups": [{"id": "g", "models": ["x"], "pools": ["week"]}]}
        self.assertEqual(billing_plans.select_quota_pools(no_hit, "y"), [])

        holding = {"status": "active", "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2027-01-01T00:00:00Z"}
        self.assertEqual(billing_plans.holding_effective_state(holding, "2026-11-30T00:00:00Z"), "scheduled")
        self.assertEqual(billing_plans.holding_effective_state(holding, "2026-12-15T00:00:00Z"), "active")
        self.assertEqual(billing_plans.holding_effective_state(holding, "2027-01-01T00:00:00Z"), "expired")
        self.assertEqual(billing_plans.holding_effective_state({**holding, "status": "cancelled"}, "2026-12-15T00:00:00Z"), "cancelled")
        self.assertEqual(billing_plans.holding_effective_state({"status": "active", "starts_at": "2026-12-01T00:00:00Z"}, "2026-12-15T00:00:00Z"), "active")

    def test_quota_evaluation_and_overage_pure(self):
        plan = {
            "quotas_json": {
                "pools": [
                    {"id": "5h", "credits": 1000, "window": "5h"},
                    {"id": "week", "credits": 5000, "window": "week", "carry_over": True, "shared": False},
                ]
            }
        }
        result = billing_plans.evaluate_plan_quota(
            plan, model="glm-5", credits_needed=1500, window_used={"5h": 200, "week": 0}, event_time="2026-12-16T00:00:00Z"
        )
        self.assertEqual(result["credits_needed"], 1500)
        self.assertEqual(result["credits_consumed"], 800)
        self.assertEqual(result["shortfall"], 700)
        self.assertTrue(result["quota_exhausted"])
        self.assertEqual(result["applicable_pools"], ["5h", "week"])
        first = result["deductions"][0]
        self.assertEqual(first["pool_id"], "5h")
        self.assertEqual(first["reset"], "rolling")
        self.assertEqual(first["remaining_before"], 800)
        self.assertEqual(first["remaining_after"], 0)
        self.assertEqual(first["credits_consumed"], 800)
        second = result["deductions"][1]
        self.assertEqual(second["carry_over"], True)
        self.assertEqual(second["shared"], False)
        self.assertEqual(second["remaining_before"], 5000)
        self.assertEqual(second["remaining_after"], 4200)
        self.assertEqual(second["reset"], "calendar")
        steps = [item["step"] for item in result["trace"]]
        self.assertEqual(steps, ["select_pools", "pool", "pool", "result"])

        no_pool = billing_plans.evaluate_plan_quota(
            {"quotas_json": {"pools": [{"id": "a", "credits": 100, "window": "month"}], "model_groups": [{"id": "g", "models": ["x"], "pools": ["a"]}]}},
            model="y", credits_needed=50, window_used={}, event_time="2026-12-16T00:00:00Z",
        )
        self.assertEqual(no_pool["credits_consumed"], 0)
        self.assertEqual(no_pool["shortfall"], 50)
        self.assertEqual(no_pool["applicable_pools"], [])
        zero = billing_plans.evaluate_plan_quota(plan, model="glm-5", credits_needed=0, window_used={}, event_time="2026-12-16T00:00:00Z")
        self.assertEqual((zero["credits_consumed"], zero["shortfall"], zero["quota_exhausted"]), (0, 0, False))

        wait = billing_plans.overage_charge({"mode": "wait", "wait_for": "5h"}, shortfall=700, credits_needed=1500, list_amount_micros=2_000_000, priced=True)
        self.assertTrue(wait["triggered"])
        self.assertTrue(wait["blocked"])
        self.assertEqual(wait["wait_for"], "5h")
        self.assertEqual(wait["amount_micros"], 0)
        api = billing_plans.overage_charge({"mode": "api_pricing", "discount_percent": "90"}, shortfall=5000, credits_needed=15000, list_amount_micros=2_000_000, priced=True)
        self.assertFalse(api["blocked"])
        self.assertEqual(api["amount_micros"], 600000)
        self.assertEqual(api["explanation"][1]["shortfall_ratio"], "1/3")
        unpriced = billing_plans.overage_charge({"mode": "api_pricing"}, shortfall=1, credits_needed=2, list_amount_micros=None, priced=False)
        self.assertIsNone(unpriced["amount_micros"])
        pack = billing_plans.overage_charge({"mode": "credit_pack", "credit_packs_allowed": True}, shortfall=10, credits_needed=20, list_amount_micros=None, priced=False)
        self.assertTrue(pack["use_credit_packs"])
        pack_denied = billing_plans.overage_charge({"mode": "credit_pack", "credit_packs_allowed": False}, shortfall=10, credits_needed=20, list_amount_micros=None, priced=False)
        self.assertFalse(pack_denied["use_credit_packs"])
        exempt = billing_plans.overage_charge({"mode": "exempt"}, shortfall=10, credits_needed=20, list_amount_micros=None, priced=False)
        self.assertEqual(exempt["amount_micros"], 0)
        self.assertFalse(exempt["blocked"])
        not_triggered = billing_plans.overage_charge({"mode": "api_pricing"}, shortfall=0, credits_needed=20, list_amount_micros=100, priced=True)
        self.assertFalse(not_triggered["triggered"])
        self.assertEqual(not_triggered["explanation"][0]["triggered"], False)


class PlanSimulateTests(PlanTestBase):
    def setUp(self):
        super().setUp()
        self.seed_plans()
        code, report, detail = self.apply([
            holding_op(),
            holding_op(id="hold-glm-team", plan_id="glm-coding-team", plan_version=1, starts_at="2026-12-01T00:00:00Z", ends_at="2027-01-01T00:00:00Z", paid_amount_micros=225600000),
            holding_op(id="hold-glm-scheduled", plan_id="glm-coding-lite", starts_at="2027-01-01T00:00:00Z", ends_at="2027-02-01T00:00:00Z"),
            holding_op(id="hold-kimi", provider_id="moonshot", plan_id="kimi-code-plus", plan_version=1, starts_at="2026-12-01T00:00:00Z", ends_at="2027-01-01T00:00:00Z", paid_amount_micros=19000000),
            holding_op(id="hold-minimax", provider_id="minimax", plan_id="minimax-m-plan-go", plan_version=1, starts_at="2026-12-01T00:00:00Z", ends_at="2027-01-01T00:00:00Z", paid_amount_micros=200000000),
        ], change_id="c_sim_holds")
        self.assertEqual(code, 0, detail)

    def simulate(self, body):
        return pricing_simulate.simulate(str(self.admin), str(self.registry), body)

    def test_simulate_plan_quota_overage_and_modes(self):
        before = self.counts()
        base = {
            "provider_id": "zhipu", "model": "glm-5", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000000},
            "plan_holding_id": "hold-glm-team", "credits_needed": 15000,
        }
        result = self.simulate(base)
        self.assertEqual(self.counts(), before)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["total_micros"], 2000000)
        self.assertNotIsInstance(result.get("credits"), dict)
        plan = result["plan"]
        self.assertEqual(plan["holding_id"], "hold-glm-team")
        self.assertEqual(plan["plan_id"], "glm-coding-team")
        self.assertEqual(plan["plan_version"], 1)
        self.assertEqual(plan["key_isolation"], "shared")
        self.assertEqual(plan["credits_needed"], 15000)
        self.assertEqual(plan["credits_consumed"], 15000)
        self.assertEqual(plan["shortfall"], 0)
        self.assertFalse(plan["quota_exhausted"])
        self.assertEqual(plan["applicable_pools"], ["5h", "week"])
        self.assertEqual(plan["overage"]["triggered"], False)

        over = self.simulate({**base, "plan_window_used": {"5h": 10000, "week": 50000}, "credits_needed": 15000})
        plan = over["plan"]
        self.assertEqual(plan["credits_consumed"], 5000)
        self.assertEqual(plan["shortfall"], 10000)
        self.assertTrue(plan["quota_exhausted"])
        self.assertEqual(plan["deductions"][0]["used_before"], 10000)
        self.assertEqual(plan["deductions"][0]["used_after"], 15000)
        self.assertEqual(plan["deductions"][0]["remaining_before"], 5000)
        self.assertEqual(plan["deductions"][0]["remaining_after"], 0)
        self.assertEqual(plan["deductions"][1]["used_after"], 55000)
        self.assertEqual(plan["overage"]["mode"], "api_pricing")
        self.assertTrue(plan["overage"]["triggered"])
        self.assertEqual(plan["overage"]["amount_micros"], 1200000)  # 2e6 * 10000/15000 * 90%
        self.assertIn("overage", [item["step"] for item in plan["trace"]])

        wait = self.simulate({
            "provider_id": "zhipu", "model": "glm-5", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000000},
            "plan_holding_id": "hold-glm-1", "credits_needed": 3000,
        })
        self.assertEqual(wait["plan"]["credits_consumed"], 2000)
        self.assertEqual(wait["plan"]["shortfall"], 1000)
        self.assertEqual(wait["plan"]["overage"]["mode"], "wait")
        self.assertTrue(wait["plan"]["overage"]["blocked"])
        self.assertEqual(wait["plan"]["overage"]["wait_for"], "5h")

        pack = self.simulate({
            "provider_id": "moonshot", "model": "kimi-k2", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "plan_holding_id": "hold-kimi", "credits_needed": 15000, "plan_window_used": {"monthly": 19000},
        })
        self.assertEqual(pack["plan"]["credits_consumed"], 1000)
        self.assertEqual(pack["plan"]["shortfall"], 14000)
        self.assertEqual(pack["plan"]["overage"]["mode"], "credit_pack")
        self.assertTrue(pack["plan"]["overage"]["use_credit_packs"])
        self.assertEqual(pack["plan"]["overage"]["amount_micros"], 0)

        go = self.simulate({
            "provider_id": "minimax", "model": "MiniMax-M4", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "plan_holding_id": "hold-minimax", "credits_needed": 500, "context": {"key_type": "plan"},
        })
        self.assertEqual(go["plan"]["applicable_pools"], ["5h", "week"])
        self.assertEqual(go["plan"]["key_isolation"], "isolated")
        self.assertEqual(go["plan"]["credits_consumed"], 500)
        other_model = self.simulate({
            "provider_id": "minimax", "model": "unlisted-model", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "plan_holding_id": "hold-minimax", "credits_needed": 500, "context": {"key_type": "plan"},
        })
        self.assertEqual(other_model["plan"]["applicable_pools"], [])
        self.assertEqual(other_model["plan"]["credits_consumed"], 0)
        self.assertEqual(other_model["plan"]["shortfall"], 500)

        zero = self.simulate({
            "provider_id": "zhipu", "model": "glm-5", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000}, "plan_holding_id": "hold-glm-1",
        })
        self.assertEqual(zero["plan"]["credits_needed"], 0)
        self.assertEqual(zero["plan"]["shortfall"], 0)
        self.assertNotIsInstance(zero.get("credits"), dict)

    def test_simulate_plan_errors_and_guard_tables(self):
        base = {
            "provider_id": "zhipu", "model": "glm-5", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000000},
            "plan_holding_id": "hold-glm-1", "credits_needed": 1000,
        }

        def expect_error(body, code, fragment=None, status=None):
            with self.assertRaises(pricing_simulate.SimulateError) as ctx:
                self.simulate(body)
            self.assertEqual(ctx.exception.code, code, ctx.exception.detail)
            if fragment:
                self.assertIn(fragment, ctx.exception.detail)
            if status is not None:
                self.assertEqual(ctx.exception.status, status)

        expect_error({**base, "plan_holding_id": "Bad Id"}, "invalid_simulate_request", "plan_holding_id")
        expect_error({**base, "provider_id": "", "plan_holding_id": "x", "credits_needed": None}, "invalid_simulate_request", "plan_holding_id 需要提供 provider_id")
        expect_error({**base, "plan_window_used": {"5h": -1}}, "invalid_simulate_request", "plan_window_used")
        expect_error({**base, "plan_window_used": []}, "invalid_simulate_request", "plan_window_used")
        expect_error({**base, "plan_holding_id": "no-such-holding"}, "plan_holding_not_found", "找不到套餐持有实例")
        expect_error({**base, "provider_id": "deepseek", "model": "deepseek-flash"}, "plan_scope_mismatch", "服务商不一致")
        expect_error({**base, "ts": "2026-11-01T00:00:00Z", "plan_holding_id": "hold-glm-scheduled"}, "plan_holding_not_active", "scheduled")
        expect_error({**base, "ts": "2027-02-01T00:00:00Z"}, "plan_holding_not_active", "expired")
        expect_error(
            {**base, "provider_id": "minimax", "model": "MiniMax-M4", "plan_holding_id": "hold-minimax", "context": {"key_type": "standard"}},
            "plan_key_isolation", "隔离",
        )
        expect_error(
            {**base, "provider_id": "moonshot", "model": "kimi-k2", "plan_holding_id": "hold-kimi", "currency": "CNY"},
            "pricing_currency_mismatch", "套餐持有币种",
        )
        # 持有引用不存在的套餐版本
        conn = sqlite3.connect(self.admin)
        conn.execute("INSERT INTO billing_plan_holdings (id, provider_id, plan_id, plan_version, provider_account_ref, starts_at, ends_at, paid_amount_micros, currency, auto_renew, status, note, created_at, updated_at) VALUES ('hold-bad-plan', 'zhipu', 'glm-coding-lite', 99, '', '2026-12-01T00:00:00Z', NULL, 0, 'CNY', 0, 'active', '', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')")
        conn.commit()
        conn.close()
        expect_error({**base, "plan_holding_id": "hold-bad-plan"}, "billing_plan_not_found", "套餐版本不存在")
        # 持有缺表 / 套餐缺表
        for table in ("billing_plans", "billing_plan_holdings"):
            broken = Path(self.tmp.name) / f"no-sim-{table}.db"
            AuthStore(broken).initialize()
            conn = sqlite3.connect(broken)
            conn.execute(f"DROP TABLE {table}")
            conn.commit()
            conn.close()
            with self.assertRaises(pricing_simulate.SimulateError) as ctx:
                pricing_simulate.simulate(str(broken), str(self.registry), base)
            self.assertEqual(ctx.exception.code, "pricing_not_ready")
            self.assertEqual(ctx.exception.status, 503)


class PlanToolTests(PlanTestBase):
    def test_tool_permissions_form_and_a2ui(self):
        self.assertIn("list_billing_plans", [item["name"] for item in chat_tools.DECLARATIONS])
        self.assertEqual(chat_tools.dispatch("list_billing_plans", {})["ok"], False)
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat._tool_allowed(role, "list_billing_plans", {}), role)
        for role in ("platform_admin", "cost_admin"):
            self.assertTrue(chat._tool_allowed(role, "propose_billing_plan_publish", {}), role)
        for role in ("ops", "internal_readonly"):
            self.assertFalse(chat._tool_allowed(role, "propose_billing_plan_publish", {}), role)
            denied = chat.run_tool("propose_billing_plan_publish", {"id": "glm-coding-lite"}, role=role)
            self.assertFalse(denied.get("ok"))
            self.assertIn("没有该工具权限", denied.get("error", ""))

        self.assertEqual(classify_route("GET", "/api/pricing/plans"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/plans/glm-coding-lite/versions"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/holdings"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/holdings/hold-glm-1"), ("action", "config.read"))

        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "list_billing_plans",
            {
                "ok": True,
                "plans": [
                    {
                        "id": "glm-coding-lite", "version": 1, "provider_id": "zhipu",
                        "provider_name": "智谱 GLM", "product_line": "glm_coding", "tier": "lite",
                        "name": "GLM Coding Plan Lite", "currency": "CNY",
                        "price_json": {"cycle": "month", "price_micros": 94000000},
                        "quotas_json": {"pools": [
                            {"id": "5h", "credits": 2000, "window": "5h"},
                            {"id": "week", "credits": 10000, "window": "week"},
                        ]},
                        "credit_charge_json": {"mode": "coefficient", "coefficient_cel": "1.0", "off_peak_percent": "50"},
                        "overage_json": {"mode": "wait", "wait_for": "5h"},
                        "eligibility_json": {"key_isolation": "shared"},
                        "effective_from": "2026-12-01T00:00:00Z", "effective_to": None, "state": "active",
                    }
                ],
                "holdings": [
                    {
                        "id": "hold-glm-1", "provider_id": "zhipu", "plan_id": "glm-coding-lite", "plan_version": 1,
                        "provider_account_ref": "acct-1", "starts_at": "2026-12-01T00:00:00Z",
                        "ends_at": "2027-01-01T00:00:00Z", "paid_amount_micros": 94000000, "currency": "CNY",
                        "auto_renew": False, "status": "active", "note": "购买 Lite", "plan_name": "GLM Coding Plan Lite",
                        "effective_state": "active",
                    }
                ],
            },
            "p",
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(blocks[0]["title"], "订阅套餐目录")
        self.assertEqual(blocks[0]["rows"][0][0], "glm-coding-lite")
        self.assertEqual(blocks[0]["rows"][0][3], "glm_coding / lite")
        self.assertIn("¥94", blocks[0]["rows"][0][6])
        self.assertIn("5h 2000", blocks[0]["rows"][0][7])
        self.assertIn("非高峰 50%", blocks[0]["rows"][0][8])
        self.assertEqual(blocks[0]["rows"][0][-1], "生效中")
        self.assertEqual(blocks[1]["title"], "套餐持有实例")
        self.assertEqual(blocks[1]["rows"][0][0], "hold-glm-1")
        self.assertEqual(blocks[1]["rows"][0][3], "生效中（active）")

        fields = [field["name"] for field in chat_write.form_spec("billing_plan_publish", {})["fields"]]
        self.assertEqual(
            fields,
            ["id", "provider_id", "product_line", "name", "tier", "currency", "price_json", "quotas_json",
             "credit_charge_json", "rate_limits_json", "overage_json", "eligibility_json",
             "effective_from", "effective_to", "note"],
        )
        base = {
            "id": "glm-coding-lite", "provider_id": "zhipu", "product_line": "glm_coding",
            "name": "GLM Coding Plan Lite", "tier": "lite", "currency": "CNY",
            "price_json": '{"cycle": "month", "price_micros": 94000000}',
            "quotas_json": '{"pools": [{"id": "5h", "credits": 2000, "window": "5h"}]}',
            "credit_charge_json": '{"mode": "coefficient", "coefficient_cel": "1.0"}',
            "rate_limits_json": '{"allowed_models": ["glm-5"]}',
            "overage_json": '{"mode": "wait", "wait_for": "5h"}',
            "eligibility_json": '{"key_isolation": "shared"}',
            "effective_from": "2026-12-01T00:00:00Z", "effective_to": "", "note": "GLM",
        }
        self.assertEqual(chat_write.validate_values("billing_plan_publish", base), [])
        for key, value in [
            ("id", "Bad Id"), ("provider_id", "Bad Provider"), ("product_line", ""), ("product_line", "Bad Line"),
            ("name", "x" * 129), ("tier", "x" * 129), ("price_json", "{bad"),
            ("quotas_json", '{"pools": []}'), ("credit_charge_json", '{"mode": "per_call"}'),
            ("rate_limits_json", '{"seats": 0}'), ("overage_json", '{"mode": "bogus"}'),
            ("eligibility_json", '{"key_isolation": "bogus"}'), ("effective_from", "bad-time"),
            ("effective_to", "bad-end"), ("note", "x" * 257),
        ]:
            bad = dict(base)
            bad[key] = value
            self.assertNotEqual(chat_write.validate_values("billing_plan_publish", bad), [], (key, value))

        self.seed_plans()
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            result = chat_tools.dispatch("list_billing_plans", {"product_line": "glm_coding", "holdings": True})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["total"], 2)
            self.assertEqual([row["id"] for row in result["plans"]], ["glm-coding-lite", "glm-coding-team"])
            self.assertEqual(result["plans"][0]["provider_name"], "智谱 GLM")
            self.assertEqual(result["holdings"], [])
            self.assertEqual(chat_tools.dispatch("list_billing_plans", {"id": "no-such-plan"})["total"], 0)

            proposed = chat_write.propose("billing_plan_publish", {
                "id": "new-plan", "provider_id": "zhipu", "product_line": "glm_coding",
                "name": "新套餐", "currency": "CNY", "effective_from": "2027-01-01T00:00:00+08:00",
            })
            self.assertTrue(proposed["ok"], proposed)
            prefills = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
            self.assertEqual(prefills["currency"], "CNY")
            self.assertIn('"price_micros"', prefills["price_json"])
            self.assertIn('"pools"', prefills["quotas_json"])
            self.assertIn('"mode": "api_price"', prefills["credit_charge_json"])
            self.assertIn('"wait_for": "5h"', prefills["overage_json"])
            self.assertEqual(proposed["form"]["action"], "plan_billing_plan_publish")
            with_proposal = chat_write.propose("billing_plan_publish", {
                "id": "new-plan", "provider_id": "zhipu", "product_line": "glm_coding",
                "name": "新套餐", "currency": "CNY", "effective_from": "2027-01-01T00:00:00+08:00",
                "proposal_id": "tp_plan_1",
            })
            self.assertTrue(with_proposal["ok"], with_proposal)
            self.assertEqual(with_proposal["defaults"].get("proposal_id"), "tp_plan_1")
            self.assertNotIn("proposal_id", [f["name"] for f in with_proposal["form"]["fields"]])

            existing = chat_write.propose("billing_plan_publish", {"id": "glm-coding-lite", "effective_from": "2027-01-01T00:00:00Z"})
            self.assertTrue(existing["ok"], existing)
            ex = {field["name"]: field.get("value") for field in existing["form"]["fields"]}
            self.assertEqual(ex["name"], "GLM Coding Plan Lite")
            self.assertEqual(ex["provider_id"], "zhipu")
            self.assertEqual(ex["product_line"], "glm_coding")
            self.assertEqual(ex["tier"], "lite")
            self.assertIn('"price_micros": 94000000', ex["price_json"])
            self.assertIn('"credits": 2000', ex["quotas_json"])
            self.assertIn("textarea", [f.get("type") for f in existing["form"]["fields"] if f["name"] == "quotas_json"])


if __name__ == "__main__":
    unittest.main()
