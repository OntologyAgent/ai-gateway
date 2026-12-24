"""V1.2 WP3：积分包 credit_pack.publish、账本 credit_ledger.append、只读接口、扣减顺序、到期与试算测试。"""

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
from server.pricing import credit_packs as credit_packs
from server.pricing import service as pricing
from server.pricing import simulate as pricing_simulate
from server.auth.store import AuthStore
from server.auth.permissions import (
    action_for_op,
    classify_route,
)


BASE_PRICE = {
    "id": "ds-flash", "version": 1, "provider_id": "deepseek", "model": "deepseek-flash",
    "native_format": "anthropic_messages", "currency": "USD",
    "input_price_micros": 300000, "output_price_micros": 1200000,
    "cache_read_price_micros": 6000, "cache_write_price_micros": None,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
    "note": None, "created_at": "2026-01-01T00:00:00Z", "change_id": "chg-base",
}


def pack_op(**overrides):
    op = {
        "op": "credit_pack.publish",
        "id": "glm-booster-10000",
        "provider_id": "zhipu",
        "kind": "pack",
        "name": "GLM 加油包 10,000 积分",
        "currency": "CNY",
        "price_json": {},
        "credits_json": {"mode": "fixed", "credits": 10000},
        "validity_json": {"months": 2},
        "limits_json": {"max_purchases_per_month": 3},
        "eligibility_json": {"usable_only_with_active_plan": True},
        "application_json": {"exempt_overage": True},
        "refund_json": {"refundable": True, "unused_only": True, "before_expiry_only": True},
        "effective_from": "2026-12-01T00:00:00Z",
        "note": "GLM 加油包",
    }
    op.update(overrides)
    return op


def kimi_op(**overrides):
    op = pack_op(
        id="kimi-extra-usage", provider_id="moonshot", kind="extra_usage",
        name="Kimi Extra Usage 超限充值", currency="USD",
        credits_json={"mode": "api_price"},
        validity_json={"never_expires": True},
        limits_json={
            "min_amount_micros": 10_000_000,
            "daily_amount_limit_micros": 1_000_000_000,
            "balance_cap_micros": 2_000_000_000,
            "max_purchases_per_day": 10,
        },
        eligibility_json={"requires_active_plan": True},
        application_json={"auto_deduct": True},
        refund_json={"refundable": False},
        note="Kimi Extra Usage",
    )
    op.update(overrides)
    return op


def minimax_op(**overrides):
    op = pack_op(
        id="minimax-credits", provider_id="minimax", kind="pack",
        name="MiniMax Credits", currency="CNY",
        credits_json={"mode": "api_price"},
        validity_json={"months": 12},
        limits_json={}, eligibility_json={},
        application_json={"priority": 10},
        refund_json={"refundable": False},
        note="MiniMax Credits",
    )
    op.update(overrides)
    return op


def glm_op(pack_id="glm-booster-10000", credits=10000, **overrides):
    return pack_op(id=pack_id, name=f"GLM 加油包 {credits} 积分",
                   credits_json={"mode": "fixed", "credits": credits}, **overrides)


def ledger_op(**overrides):
    op = {
        "op": "credit_ledger.append",
        "provider_id": "zhipu",
        "wallet_id": "w-glm",
        "entry_type": "topup",
        "source_kind": "pack",
        "source_id": "glm-booster-10000",
        "source_version": 1,
        "credits": 10000,
        "amount_micros": 10_000_000,
        "currency": "CNY",
        "scope_json": {},
        "effective_from": "2026-12-01T00:00:00Z",
        "expires_at": "2027-02-01T00:00:00Z",
        "priority": 0,
        "cost_basis": "cash",
        "note": "购买加油包",
    }
    op.update(overrides)
    return op


class CreditTestBase(unittest.TestCase):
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

    def apply(self, ops, change_id="c_pack_1", reason="积分包测试"):
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry))

    def counts(self):
        conn = sqlite3.connect(self.admin)
        try:
            return {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("provider_credit_packs", "provider_credit_ledger", "pricing_changes")
            }
        finally:
            conn.close()

    def seed_catalog(self):
        code, report, detail = self.apply([
            glm_op("glm-booster-10000", 10000),
            glm_op("glm-booster-30000", 30000),
            kimi_op(),
            minimax_op(),
        ], change_id="c_seed_packs")
        self.assertEqual(code, 0, detail)
        self.assertTrue(report["ok"])


class CreditPackPublishTests(CreditTestBase):
    def test_publish_catalog_versioning_read_and_audit(self):
        ops = [glm_op("glm-booster-10000", 10000), glm_op("glm-booster-30000", 30000), kimi_op(), minimax_op()]
        code, report, detail = pricing.plan_price_change(ops, "c_pack_1", str(self.admin), str(self.registry))
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        self.assertFalse(report["reload_required"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "credit_pack.publish")
        self.assertEqual(change["id"], "glm-booster-10000@v1")
        after = change["after"]
        self.assertEqual(after["kind"], "pack")
        self.assertEqual(after["credits_json"], {"mode": "fixed", "credits": 10000})
        self.assertEqual(after["validity_json"], {"months": 2})
        self.assertEqual(after["limits_json"], {"max_purchases_per_month": 3})
        self.assertEqual(after["application_json"], {"exempt_overage": True})
        self.assertEqual(after["refund_json"]["unused_only"], True)

        before = self.counts()
        code, report, detail = self.apply(ops)
        self.assertEqual(code, 0, detail)
        after_counts = self.counts()
        self.assertEqual(after_counts["provider_credit_packs"], before["provider_credit_packs"] + 4)
        self.assertEqual(after_counts["pricing_changes"], before["pricing_changes"] + 1)

        rows = pricing.list_credit_packs(str(self.admin), str(self.registry), now=1797400000.0)
        self.assertEqual([row["id"] for row in rows], ["glm-booster-10000", "glm-booster-30000", "kimi-extra-usage", "minimax-credits"])
        glm_row = rows[0]
        self.assertEqual(glm_row["provider_name"], "智谱 GLM")
        self.assertEqual(glm_row["state"], "active")
        self.assertEqual(glm_row["credits_json"], {"mode": "fixed", "credits": 10000})
        self.assertEqual(glm_row["validity_json"], {"months": 2})
        self.assertEqual(glm_row["eligibility_json"], {"usable_only_with_active_plan": True})
        kimi_row = next(row for row in rows if row["id"] == "kimi-extra-usage")
        self.assertEqual(kimi_row["kind"], "extra_usage")
        self.assertEqual(kimi_row["credits_json"], {"mode": "api_price"})
        self.assertEqual(kimi_row["validity_json"], {"never_expires": True})
        self.assertEqual(kimi_row["limits_json"]["min_amount_micros"], 10_000_000)
        self.assertEqual(kimi_row["eligibility_json"], {"requires_active_plan": True})
        self.assertEqual(kimi_row["refund_json"], {"refundable": False})

        self.assertEqual(len(pricing.list_credit_packs(str(self.admin), str(self.registry), id_filter="minimax-credits")), 1)
        self.assertEqual(len(pricing.list_credit_packs(str(self.admin), str(self.registry), provider_id_filter="zhipu")), 2)
        self.assertEqual(len(pricing.list_credit_packs(str(self.admin), str(self.registry), provider_id_filter="")), 0)
        self.assertEqual([row["id"] for row in pricing.list_credit_packs(str(self.admin), str(self.registry), kind_filter="extra_usage")], ["kimi-extra-usage"])
        self.assertEqual(len(pricing.list_credit_packs(str(self.admin), str(self.registry), limit=2)), 2)

        detail_pack = pricing.get_credit_pack(str(self.admin), str(self.registry), "glm-booster-10000", now=1797400000.0)
        assert detail_pack is not None
        self.assertEqual(detail_pack["version"], 1)
        self.assertEqual(detail_pack["state"], "active")
        self.assertIsNone(pricing.get_credit_pack(str(self.admin), str(self.registry), "glm-booster-10000", version=99))
        self.assertIsNone(pricing.get_credit_pack(str(self.admin), str(self.registry), "no-such-pack"))
        self.assertEqual(pricing.list_credit_pack_versions(str(self.admin), str(self.registry), "no-such-pack"), [])

        # v2 自动关闭 v1；改面额 / 价格 / 限制合法
        code, report, detail = self.apply([
            glm_op("glm-booster-10000", 12000, effective_from="2027-01-01T00:00:00Z",
                   limits_json={"max_purchases_per_month": 5}, note="调整面额"),
        ], change_id="c_pack_2", reason="积分包调额")
        self.assertEqual(code, 0, detail)
        assert report is not None
        after2 = report["changes"][0]["after"]
        self.assertEqual(after2["version"], 2)
        self.assertEqual(after2["closed_previous_version"], 1)
        self.assertEqual(after2["closed_previous_effective_to"], "2027-01-01T00:00:00Z")
        at_2027 = 1819756800.0
        history = pricing.list_credit_pack_versions(str(self.admin), str(self.registry), "glm-booster-10000", now=at_2027)
        self.assertEqual([item["version"] for item in history], [2, 1])
        self.assertEqual([item["state"] for item in history], ["active", "expired"])
        self.assertEqual(history[1]["effective_to"], "2027-01-01T00:00:00Z")
        self.assertEqual(history[1]["credits_json"], {"mode": "fixed", "credits": 10000})
        self.assertEqual(history[0]["credits_json"], {"mode": "fixed", "credits": 12000})
        self.assertEqual(history[0]["limits_json"], {"max_purchases_per_month": 5})

        changes = pricing.pricing_changes(str(self.admin), limit=10)
        seed_audit = next(row for row in changes if row["reason"] == "积分包测试")
        self.assertEqual(seed_audit["category"], "price")
        self.assertEqual(seed_audit["result"], "applied")
        self.assertEqual(seed_audit["ops"][0]["op"], "credit_pack.publish")
        # 权限映射与敏感操作
        self.assertEqual(action_for_op("credit_pack.publish"), "price.write")
        self.assertEqual(action_for_op("credit_ledger.append"), "price.write")
        self.assertEqual(main._sensitive_ops([{"op": "credit_pack.publish"}, {"op": "credit_ledger.append"}]),
                         ["credit_ledger.append", "credit_pack.publish"])
        self.assertEqual(main._sensitive_ops([{"op": "credit_pack.publish"}]), ["credit_pack.publish"])
        impact = main._estimate_impact({"changes": [{"op": "credit_pack.publish"}, {"op": "credit_ledger.append"}]})
        self.assertTrue(impact["available"])
        self.assertEqual(impact["model_groups"], [])

    def test_publish_validation_and_conflicts(self):
        self.seed_catalog()
        code, report, detail = self.apply([
            glm_op("glm-booster-10000", 10000, effective_from="2027-01-01T00:00:00Z", effective_to="2027-12-01T00:00:00Z"),
        ], change_id="c_v2")
        self.assertEqual(code, 0, detail)
        bad_cases = [
            (glm_op("glm-booster-10000", 10000, effective_from="2027-01-01T00:00:00Z"), "不能早于或等于最近版本"),
            (glm_op("glm-booster-10000", 10000, effective_from="2027-06-01T00:00:00Z"), "重叠"),
            (glm_op("glm-booster-10000", 10000, effective_from="2028-01-01T00:00:00Z", provider_id="deepseek"), "建好后不可修改"),
            (pack_op(id="glm-booster-10000", kind="balance_topup", credits_json={"mode": "api_price"},
                     effective_from="2028-01-01T00:00:00Z"), "建好后不可修改"),
            (glm_op("glm-booster-10000", 10000, effective_from="2028-01-01T00:00:00Z", currency="USD"), "建好后不可修改"),
            (glm_op(effective_from="bad-time"), "生效起时间不合法"),
            (glm_op(effective_from="2028-01-01T00:00:00Z", effective_to="2028-01-01T00:00:00Z"), "生效止必须晚于生效起"),
            (pack_op(id="Bad Id"), "积分包编号非法"),
            (pack_op(id="ok-id", provider_id="Bad Provider"), "服务商编号非法"),
            (pack_op(id="ok-id", kind="bogus"), "积分包类型(kind)非法"),
            (pack_op(id="ok-id", name=""), "积分包名称不能为空"),
            (pack_op(id="ok-id", name="x" * 129), "积分包名称最长"),
            (pack_op(id="ok-id", currency="EUR"), "币种不支持"),
            (pack_op(id="ok-id", provider_id="no-such-provider"), "服务商不存在"),
            (pack_op(id="ok-id", price_json={"bad": 1}), "price_json：有未知字段"),
            (pack_op(id="ok-id", price_json={"price_micros": -1}), "price_json.price_micros 超出范围"),
            (pack_op(id="ok-id", credits_json={"mode": "fixed"}), "credits_json.credits"),
            (pack_op(id="ok-id", credits_json={"mode": "api_price", "credits": 1}), "api_price 模式不能同时填写 credits"),
            (pack_op(id="ok-id", kind="extra_usage", credits_json={"mode": "fixed", "credits": 1}), "非 pack 类型只能用 api_price"),
            (pack_op(id="ok-id", validity_json={}), "validity_json 需要"),
            (pack_op(id="ok-id", validity_json={"never_expires": True, "months": 1}), "never_expires 为 true"),
            (pack_op(id="ok-id", validity_json={"days": 1, "months": 1}), "只能填一个"),
            (pack_op(id="ok-id", validity_json={"days": 0}), "validity_json.days"),
            (pack_op(id="ok-id", limits_json={"max_purchases_per_month": 0, "min_amount_micros": 5, "max_amount_micros": 1}), "不能小于"),
            (pack_op(id="ok-id", limits_json={"max_purchases_per_day": -1}), "max_purchases_per_day"),
            (pack_op(id="ok-id", eligibility_json={"requires_active_plan": "yes"}), "eligibility_json.requires_active_plan"),
            (pack_op(id="ok-id", application_json={"priority": 200000}), "application_json.priority"),
            (pack_op(id="ok-id", application_json={"exempt_overage": 1}), "application_json.exempt_overage"),
            (pack_op(id="ok-id", refund_json={"unused_only": "yes"}), "refund_json.unused_only"),
            (pack_op(id="ok-id", note="x" * 257), "备注最长"),
        ]
        for index, (op, fragment) in enumerate(bad_cases):
            with self.subTest(index=index, fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], f"c_bad_{index}", str(self.admin), str(self.registry))
                if report is None:
                    self.fail(f"{fragment} 应返回报告：{detail}")
                self.assertFalse(report["ok"], report)
                self.assertIn(fragment, "；".join(report["errors"]))
        doc_cases = [
            ("未知字段", pack_op(id="ok-id", extra=1)),
            ("未知操作", {"op": "credit_pack.delete", "id": "x"}),
            ("缺少字符串字段：name", pack_op(id="ok-id", name=None)),
            ("credits_json 必须是 JSON 对象", pack_op(id="ok-id", credits_json=["x"])),
            ("字段 note 必须是字符串", pack_op(id="ok-id", note=123)),
        ]
        for fragment, op in doc_cases:
            with self.subTest(fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], "c_doc", str(self.admin), str(self.registry))
                self.assertEqual(code, 2)
                self.assertIsNone(report)
                self.assertIn(fragment, detail or "")
        code, report, detail = pricing.plan_price_change([pack_op(), pack_op()], "c_dup", str(self.admin), str(self.registry))
        self.assertEqual(code, 2)
        assert report is not None
        self.assertTrue(any("只能发布一次" in item for item in report["errors"]))

    def test_mixed_price_fee_pack_document_and_read_guards(self):
        self.assertEqual(self.apply([ledger_op()], change_id="c_mix0")[0], 0)
        price = {
            "op": "price.publish", "id": "mix-price", "provider_id": "deepseek",
            "model": "mix-model", "native_format": "openai_chat", "currency": "USD",
            "input_price_micros": 100000, "output_price_micros": 200000,
            "cache_read_price_micros": 10000, "effective_from": "2026-12-01T00:00:00Z",
        }
        fee = {
            "op": "provider_fee.publish", "id": "mix-fee", "provider_id": "deepseek",
            "name": "混合平台费", "fee_type": "platform_fee", "basis": "topup_amount",
            "currency": "USD", "charge_to": "on_top", "condition_json": {},
            "effect_json": {"percentage": "1"}, "effective_from": "2026-12-01T00:00:00Z",
        }
        code, report, detail = self.apply([price, fee, glm_op("mix-pack", 100)], change_id="c_mix")
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertEqual([c["op"] for c in report["changes"]], ["price.publish", "provider_fee.publish", "credit_pack.publish"])
        self.assertTrue(pricing.has_price_ops([{"op": "credit_pack.publish"}]))
        self.assertTrue(pricing.is_price_only_ops([{"op": "credit_pack.publish"}, {"op": "credit_ledger.append"}]))
        self.assertFalse(pricing.is_price_only_ops([{"op": "credit_pack.publish"}, {"op": "provider.upsert"}]))

        missing_admin = Path(self.tmp.name) / "missing.db"
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_credit_packs(str(missing_admin), str(self.registry))
        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_credit_packs(str(empty), str(self.registry))
        # 缺 provider_credit_packs 表
        no_pack = Path(self.tmp.name) / "no-pack.db"
        AuthStore(no_pack).initialize()
        conn = sqlite3.connect(no_pack)
        conn.execute("DROP TABLE provider_credit_packs")
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_credit_packs(str(no_pack), str(self.registry))
        code, report, detail = pricing.plan_price_change([pack_op()], "c_no_pack", str(no_pack), str(self.registry))
        self.assertEqual(code, 4)
        self.assertIsNone(report)
        self.assertIn("provider_credit_packs", detail or "")
        # 坏 JSON 读取失败关闭
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO provider_credit_packs (id, version, provider_id, kind, name, currency, effective_from,"
            " effective_to, price_json, credits_json, validity_json, limits_json, eligibility_json,"
            " application_json, refund_json, note, created_at, change_id)"
            " VALUES ('broken', 1, '', 'pack', '坏数据', 'USD', '2026-01-01T00:00:00Z', NULL,"
            " '{}', '{bad', '{}', '{}', '{}', '{}', '{}', NULL, '2026-01-01T00:00:00Z', 'chg')"
        )
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_credit_packs(str(self.admin), str(self.registry))
        self.assertEqual(classify_route("GET", "/api/pricing/credit-packs"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/credit-packs/glm-booster-10000"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/credit-packs/glm-booster-10000/versions"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/ledger"), ("action", "config.read"))
        self.assertIsNone(classify_route("POST", "/api/pricing/credit-packs"))
        self.assertIsNone(classify_route("POST", "/api/pricing/ledger"))


class CreditLedgerTests(CreditTestBase):
    def test_append_validation_read_and_balances(self):
        self.seed_catalog()
        code, report, detail = pricing.plan_price_change([ledger_op()], "c_l1", str(self.admin), str(self.registry))
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "credit_ledger.append")
        self.assertEqual(change["id"], "zhipu:topup")
        self.assertEqual(change["after"]["credits"], 10000)
        self.assertEqual(change["after"]["expires_at"], "2027-02-01T00:00:00Z")
        code, report, detail = self.apply([
            ledger_op(),
            ledger_op(entry_type="deduct", source_kind="usage", source_id="req-1", credits=-3000,
                      expires_at=None, effective_from="2026-12-02T00:00:00Z", note="调用扣减"),
            ledger_op(entry_type="refund", source_kind="refund", credits=-1000, expires_at=None,
                      effective_from="2026-12-03T00:00:00Z", note="部分退款"),
            ledger_op(provider_id="deepseek", wallet_id="w-ds", source_kind="manual", source_id=None,
                      credits=500, currency="USD", expires_at="2026-12-10T00:00:00Z",
                      effective_from="2026-12-01T00:00:00Z", cost_basis="promo", note="赠送"),
        ], change_id="c_l2", reason="账本测试")
        self.assertEqual(code, 0, detail)
        ledger = pricing.list_credit_ledger(str(self.admin), str(self.registry), now=1797400000.0)
        self.assertEqual(len(ledger["entries"]), 4)
        self.assertEqual(ledger["entries"][0]["note"], "赠送")  # id DESC
        self.assertEqual([entry["entry_type"] for entry in ledger["entries"]], ["topup", "refund", "deduct", "topup"])
        balances = {(item["provider_id"], item["wallet_id"]): item for item in ledger["balances"]}
        self.assertEqual(balances[("zhipu", "w-glm")]["available_credits"], 6000)
        self.assertEqual(balances[("zhipu", "w-glm")]["expired_credits"], 0)
        self.assertEqual(balances[("deepseek", "w-ds")]["available_credits"], 0)
        self.assertEqual(balances[("deepseek", "w-ds")]["expired_credits"], 500)
        self.assertEqual(len(pricing.list_credit_ledger(str(self.admin), str(self.registry), provider_id_filter="zhipu")["entries"]), 3)
        self.assertEqual(len(pricing.list_credit_ledger(str(self.admin), str(self.registry), wallet_id_filter="w-ds")["entries"]), 1)
        self.assertEqual(len(pricing.list_credit_ledger(str(self.admin), str(self.registry), entry_type_filter="deduct")["entries"]), 1)
        self.assertEqual(len(pricing.list_credit_ledger(str(self.admin), str(self.registry), limit=2)["entries"]), 2)
        # 账本写审计，分类 price
        changes = pricing.pricing_changes(str(self.admin), limit=10)
        ledger_audit = next(row for row in changes if row["reason"] == "账本测试")
        self.assertEqual(ledger_audit["category"], "price")
        self.assertEqual([op["op"] for op in ledger_audit["ops"]], ["credit_ledger.append"] * 4)

        bad_cases = [
            (ledger_op(provider_id=""), "服务商编号(provider_id)必填"),
            (ledger_op(provider_id="Bad Id"), "服务商编号非法"),
            (ledger_op(provider_id="no-such-provider"), "服务商不存在"),
            (ledger_op(entry_type="bogus"), "账本条目类型(entry_type)非法"),
            (ledger_op(entry_type="topup", credits=-1), "topup 条目的 credits 必须是正整数"),
            (ledger_op(entry_type="grant", credits=0), "grant 条目的 credits 必须是正整数"),
            (ledger_op(entry_type="deduct", credits=5), "deduct 条目的 credits 必须是负整数"),
            (ledger_op(entry_type="expire", credits=5), "expire 条目的 credits 必须是负整数"),
            (ledger_op(entry_type="refund", credits=5), "refund 条目的 credits 必须是负整数"),
            (ledger_op(entry_type="adjust", credits=0), "adjust 条目的 credits 不能为 0"),
            (ledger_op(source_kind=""), "来源类型(source_kind)必填"),
            (ledger_op(source_version=0), "来源版本(source_version)"),
            (ledger_op(amount_micros=-1), "金额(amount_micros)"),
            (ledger_op(currency="EUR"), "币种不支持"),
            (ledger_op(scope_json={"unknown": "x"}), "scope_json 有未知字段"),
            (ledger_op(scope_json={"model": 123}), "scope_json.model"),
            (ledger_op(effective_from="bad-time"), "生效时间不合法"),
            (ledger_op(expires_at="bad-end"), "到期时间不合法"),
            (ledger_op(effective_from="2026-12-05T00:00:00Z", expires_at="2026-12-05T00:00:00Z"), "到期时间必须晚于生效时间"),
            (ledger_op(priority=200000), "优先级(priority)"),
            (ledger_op(cost_basis="x" * 33), "成本基础(cost_basis)"),
            (ledger_op(note="x" * 257), "备注最长"),
        ]
        for index, (op, fragment) in enumerate(bad_cases):
            with self.subTest(index=index, fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], f"c_lbad_{index}", str(self.admin), str(self.registry))
                if report is None:
                    self.fail(f"{fragment} 应返回报告：{detail}")
                self.assertFalse(report["ok"], report)
                self.assertIn(fragment, "；".join(report["errors"]))
        for fragment, op in [
            ("未知字段", ledger_op(extra=1)),
            ("缺少字符串字段：entry_type", ledger_op(entry_type=None)),
            ("credits 必须是整数", ledger_op(credits="10")),
            ("scope_json 必须是 JSON 对象", ledger_op(scope_json=["x"])),
        ]:
            with self.subTest(fragment=fragment):
                code, report, detail = pricing.plan_price_change([op], "c_ldoc", str(self.admin), str(self.registry))
                self.assertEqual(code, 2)
                self.assertIsNone(report)
                self.assertIn(fragment, detail or "")

        no_ledger = Path(self.tmp.name) / "no-ledger.db"
        AuthStore(no_ledger).initialize()
        conn = sqlite3.connect(no_ledger)
        conn.execute("DROP TABLE provider_credit_ledger")
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_credit_ledger(str(no_ledger), str(self.registry))
        code, report, detail = pricing.plan_price_change([ledger_op()], "c_no_l", str(no_ledger), str(self.registry))
        self.assertEqual(code, 4)
        self.assertIn("provider_credit_ledger", detail or "")

    def test_corrupt_scope_json_fails_closed(self):
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO provider_credit_ledger (provider_id, wallet_id, entry_type, source_kind, credits,"
            " currency, scope_json, created_at) VALUES ('zhipu', '', 'topup', 'manual', 10, 'USD', '{bad',"
            " '2026-12-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_credit_ledger(str(self.admin), str(self.registry))


class CreditRulesPureTests(unittest.TestCase):
    def cfg(self, op):
        return {
            "kind": op["kind"], "currency": op["currency"],
            "price_json": op["price_json"], "credits_json": op["credits_json"],
            "validity_json": op["validity_json"], "limits_json": op["limits_json"],
            "eligibility_json": op["eligibility_json"], "application_json": op["application_json"],
            "refund_json": op["refund_json"],
        }

    def test_kimi_purchase_limits_and_eligibility(self):
        kimi = self.cfg(kimi_op())
        at = "2026-12-01T00:00:00Z"
        ok, errors = credit_packs.validate_purchase(kimi, amount_micros=10_000_000, purchased_at=at, has_active_plan=True)
        self.assertEqual(errors, [])
        assert ok is not None
        self.assertEqual(ok["credits"], 10_000_000)
        self.assertIsNone(ok["expires_at"])
        self.assertEqual(ok["amount_micros"], 10_000_000)
        _, errors = credit_packs.validate_purchase(kimi, amount_micros=9_999_999, purchased_at=at, has_active_plan=True)
        self.assertTrue(any("最低额" in item for item in errors))
        _, errors = credit_packs.validate_purchase(kimi, amount_micros=10_000_000, purchased_at=at, has_active_plan=False)
        self.assertTrue(any("有效套餐" in item for item in errors))
        _, errors = credit_packs.validate_purchase(kimi, amount_micros=10_000_000, purchased_at=at, has_active_plan=True, purchases_today=10)
        self.assertTrue(any("今日购买次数" in item for item in errors))
        _, errors = credit_packs.validate_purchase(kimi, amount_micros=10_000_000, purchased_at=at, has_active_plan=True, amount_today_micros=995_000_000)
        self.assertTrue(any("每日累计购买上限" in item for item in errors))
        ok, errors = credit_packs.validate_purchase(kimi, amount_micros=10_000_000, purchased_at=at, has_active_plan=True, amount_today_micros=990_000_000)
        self.assertEqual(errors, [])
        _, errors = credit_packs.validate_purchase(kimi, amount_micros=10_000_000, purchased_at=at, has_active_plan=True, current_balance_credits=1_995_000_000)
        self.assertTrue(any("余额上限" in item for item in errors))
        _, errors = credit_packs.validate_purchase(kimi, amount_micros=None, purchased_at=at, has_active_plan=True)
        self.assertTrue(any("金额必须大于 0" in item for item in errors))

    def test_glm_tiers_validity_refund_and_minimax(self):
        glm = self.cfg(glm_op("glm-booster-10000", 10000))
        purchased = "2026-01-31T00:00:00Z"
        ok, errors = credit_packs.validate_purchase(glm, amount_micros=None, purchased_at=purchased)
        self.assertEqual(errors, [])
        assert ok is not None
        self.assertEqual(ok["credits"], 10000)
        self.assertEqual(ok["expires_at"], "2026-03-31T00:00:00Z")  # 2 个月，月末取当月最后一天
        self.assertTrue(ok["exempt_overage"])
        for credits in (10000, 30000, 70000):
            op = self.cfg(glm_op(f"glm-booster-{credits}", credits))
            self.assertEqual(credit_packs.validate_credits(op["credits_json"], "pack"), [])
        _, errors = credit_packs.validate_purchase(glm, amount_micros=None, purchased_at=purchased, purchases_this_month=3)
        self.assertTrue(any("本自然月购买次数" in item for item in errors))
        self.assertEqual(credit_packs.validate_refund_pack(glm, remaining_credits=10000, total_credits=10000, at="2026-02-01T00:00:00Z", expires_at=ok["expires_at"]), [])
        self.assertTrue(any("仅完全未使用" in item for item in credit_packs.validate_refund_pack(glm, remaining_credits=9000, total_credits=10000, at="2026-02-01T00:00:00Z", expires_at=ok["expires_at"])))
        self.assertTrue(any("已过期" in item for item in credit_packs.validate_refund_pack(glm, remaining_credits=10000, total_credits=10000, at="2026-04-01T00:00:00Z", expires_at=ok["expires_at"])))
        kimi = self.cfg(kimi_op())
        self.assertTrue(any("不可退款" in item for item in credit_packs.validate_refund_pack(kimi, remaining_credits=10, total_credits=10, at="2026-12-02T00:00:00Z", expires_at=None)))
        minimax = self.cfg(minimax_op())
        ok, errors = credit_packs.validate_purchase(minimax, amount_micros=5_000_000, purchased_at="2026-12-01T00:00:00Z")
        self.assertEqual(errors, [])
        assert ok is not None
        self.assertEqual(ok["credits"], 5_000_000)
        self.assertEqual(ok["expires_at"], "2027-12-01T00:00:00Z")
        self.assertFalse(ok["requires_active_plan"])

    def test_expires_calendar_and_api_price_credits(self):
        self.assertIsNone(credit_packs.compute_expires_at({"never_expires": True}, "2026-12-01T00:00:00Z"))
        self.assertEqual(credit_packs.compute_expires_at({"days": 30}, "2026-12-01T00:00:00Z"), "2026-12-31T00:00:00Z")
        self.assertEqual(credit_packs.compute_expires_at({"months": 2}, "2026-12-15T08:30:00Z"), "2027-02-15T08:30:00Z")
        self.assertEqual(credit_packs.compute_expires_at({"months": 1}, "2026-01-31T00:00:00Z"), "2026-02-28T00:00:00Z")
        self.assertEqual(credit_packs.pack_credits({"mode": "fixed", "credits": 10000}, None), (10000, None))
        self.assertEqual(credit_packs.pack_credits({"mode": "api_price"}, 12_345), (12_345, None))
        self.assertEqual(credit_packs.pack_credits({"mode": "api_price"}, None), (None, "api_price 模式需要提供购买金额"))


class CreditLedgerPureTests(unittest.TestCase):
    def lot(self, entry_id, credits, **overrides):
        entry = {
            "id": entry_id, "provider_id": "p", "wallet_id": "w", "entry_type": "topup",
            "source_kind": "pack", "source_id": "pack-1", "source_version": 1,
            "credits": credits, "currency": "USD", "scope_json": {}, "effective_from": "2026-01-01T00:00:00Z",
            "expires_at": None, "priority": 0, "cost_basis": "cash", "created_at": "2026-01-01T00:00:00Z",
        }
        entry.update(overrides)
        return entry

    def test_deduction_order_scope_priority_expiry_cost_basis_and_time(self):
        entries = [
            self.lot(1, 100, expires_at="2027-06-01T00:00:00Z", created_at="2026-01-01T00:00:00Z"),
            self.lot(2, 100, priority=5, expires_at="2027-03-01T00:00:00Z"),
            self.lot(3, 100, scope_json={"model": "m1"}, expires_at="2027-12-01T00:00:00Z"),
            self.lot(4, 100, expires_at=None),
            self.lot(5, 100, expires_at="2027-03-01T00:00:00Z", cost_basis="promo"),
        ]
        at = "2026-12-16T00:00:00Z"
        plan = credit_packs.plan_credit_deduction(
            entries, provider_id="p", wallet_id="w", credits_needed=450, context={"model": "m1"}, at=at,
        )
        self.assertEqual([item["entry_id"] for item in plan["allocated"]], [3, 2, 5, 1, 4])
        self.assertEqual([item["credits"] for item in plan["allocated"]], [100, 100, 100, 100, 50])
        self.assertEqual(plan["covered"], 450)
        self.assertEqual(plan["shortfall"], 0)
        self.assertEqual(plan["balances_before"]["available_credits"], 500)
        self.assertEqual(plan["balances_after"]["available_credits"], 50)
        # 范围不匹配的批次不参与扣减
        plan2 = credit_packs.plan_credit_deduction(
            entries, provider_id="p", wallet_id="w", credits_needed=100, context={"model": "other"}, at=at,
        )
        self.assertEqual(plan2["allocated"][0]["entry_id"], 2)

    def test_expiry_replay_expire_refund_and_unapplied(self):
        entries = [
            self.lot(1, 100, expires_at="2026-12-10T00:00:00Z"),
            self.lot(2, 100, expires_at="2027-06-01T00:00:00Z", cost_basis="cash"),
            self.lot(3, -150, entry_type="deduct", effective_from="2026-12-05T00:00:00Z", created_at="2026-12-05T00:00:00Z"),
            self.lot(4, -50, entry_type="refund", effective_from="2026-12-06T00:00:00Z", created_at="2026-12-06T00:00:00Z"),
        ]
        at = "2026-12-16T00:00:00Z"
        replay = credit_packs.replay_ledger(entries, at)
        # 负条目按到期早优先：先吃 lot1 100 再吃 lot2 50（deduct -150）；refund -50 再吃 lot2 50
        balances = replay["balances"][0]
        self.assertEqual(balances["available_credits"], 0)
        self.assertEqual(balances["expired_credits"], 0)
        self.assertEqual(replay["unapplied_credits"], 0)
        # 只过期不扣减
        only_lot = [self.lot(1, 100, expires_at="2026-12-10T00:00:00Z")]
        snapshot = credit_packs.replay_ledger(only_lot, at)["balances"][0]
        self.assertEqual(snapshot["available_credits"], 0)
        self.assertEqual(snapshot["expired_credits"], 100)
        # expire 条目只消费已到期批次
        with_expire = only_lot + [self.lot(2, -40, entry_type="expire", effective_from="2026-12-11T00:00:00Z", created_at="2026-12-11T00:00:00Z", expires_at=None)]
        snapshot2 = credit_packs.replay_ledger(with_expire, at)["balances"][0]
        self.assertEqual(snapshot2["available_credits"], 0)
        self.assertEqual(snapshot2["expired_credits"], 60)
        # 扣减超出余额：未消化数
        over = credit_packs.plan_credit_deduction(only_lot + [self.lot(2, 100)], provider_id="p", wallet_id="w", credits_needed=300, context={}, at=at)
        self.assertEqual(over["covered"], 100)
        self.assertEqual(over["shortfall"], 200)

    def test_scope_helpers_and_validators(self):
        self.assertEqual(credit_packs.scope_specificity({"model": "m", "provider_id": "p"}), 2)
        self.assertTrue(credit_packs.scope_matches({}, {}))
        self.assertTrue(credit_packs.scope_matches({"model": "m"}, {"model": "m", "provider_id": "p"}))
        self.assertFalse(credit_packs.scope_matches({"model": "m"}, {}))
        self.assertEqual(credit_packs.validate_scope({"provider_id": "p", "model": "m"}), [])
        self.assertTrue(credit_packs.validate_scope({"bad": "x"}))
        self.assertTrue(credit_packs.validate_scope({"model": 1}))


class CreditSimulateTests(CreditTestBase):
    def setUp(self):
        super().setUp()
        self.seed_catalog()
        code, report, detail = self.apply([
            ledger_op(),
            ledger_op(source_id="glm-booster-30000", source_version=1, credits=30000, expires_at="2027-03-01T00:00:00Z",
                      effective_from="2026-12-01T00:01:00Z", cost_basis="cash"),
            ledger_op(provider_id="deepseek", wallet_id="", source_kind="manual", source_id=None, credits=1000,
                      currency="USD", scope_json={}, expires_at=None, effective_from="2026-12-01T00:00:00Z"),
        ], change_id="c_sim_ledger")
        self.assertEqual(code, 0, detail)

    def simulate(self, body):
        return pricing_simulate.simulate(str(self.admin), str(self.registry), body)

    def test_simulate_credit_deduction_balances_and_exemption(self):
        before = self.counts()
        result = self.simulate({
            "provider_id": "zhipu", "model": "glm-5", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "credits_needed": 50000, "wallet_id": "w-glm",
        })
        self.assertEqual(self.counts(), before)
        self.assertEqual(result["ok"], True)
        credits = result["credits"]
        self.assertEqual(credits["needed"], 50000)
        self.assertEqual(credits["covered"], 40000)
        self.assertEqual(credits["shortfall"], 10000)
        self.assertEqual(credits["exempted"], 10000)  # GLM 超包自动豁免
        self.assertEqual(credits["uncovered"], 0)
        self.assertEqual([item["credits"] for item in credits["allocated"]], [10000, 30000])
        self.assertEqual(credits["balances_before"]["available_credits"], 40000)
        self.assertEqual(credits["balances_after"]["available_credits"], 0)
        steps = [item["step"] for item in credits["trace"]]
        self.assertIn("allocate", steps)
        self.assertEqual(steps[-1], "exempt")
        # 未超余额时按到期早 / 优先级顺序扣减，无豁免步骤
        small = self.simulate({
            "provider_id": "deepseek", "model": "deepseek-flash", "native_format": "anthropic_messages",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000}, "credits_needed": 500,
        })
        self.assertEqual(small["credits"]["covered"], 500)
        self.assertEqual(small["credits"]["allocated"][0]["source_kind"], "manual")
        self.assertEqual(small["credits"]["balances_before"]["available_credits"], 1000)
        self.assertEqual(small["credits"]["balances_after"]["available_credits"], 500)
        self.assertEqual(small["credits"]["exempted"], 0)
        # 超出余额且无豁免：mark uncovered
        over = self.simulate({
            "provider_id": "deepseek", "model": "deepseek-flash", "native_format": "anthropic_messages",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000}, "credits_needed": 1500,
        })
        self.assertEqual(over["credits"]["covered"], 1000)
        self.assertEqual(over["credits"]["exempted"], 0)
        self.assertEqual(over["credits"]["uncovered"], 500)
        self.assertEqual(over["credits"]["trace"][-1]["step"], "uncovered")
        # 范围不匹配的批次不参与（GLM 批次无 scope，不配置 model 也命中）
        other_wallet = self.simulate({
            "provider_id": "zhipu", "model": "glm-5", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
            "credits_needed": 100, "wallet_id": "no-such-wallet",
        })
        self.assertEqual(other_wallet["credits"]["covered"], 0)
        self.assertEqual(other_wallet["credits"]["exempted"], 0)
        self.assertEqual(other_wallet["credits"]["uncovered"], 100)

    def test_simulate_credit_errors_and_read_only(self):
        base = {
            "provider_id": "zhipu", "model": "glm-5", "native_format": "openai_chat",
            "ts": "2026-12-16T12:00:00Z", "usage": {"input_tokens": 1000},
        }
        def expect_error(body, code, fragment=None, status=None):
            with self.assertRaises(pricing_simulate.SimulateError) as ctx:
                self.simulate(body)
            self.assertEqual(ctx.exception.code, code, ctx.exception.detail)
            if fragment:
                self.assertIn(fragment, ctx.exception.detail)
            if status is not None:
                self.assertEqual(ctx.exception.status, status)

        expect_error({**base, "credits_needed": -1}, "invalid_simulate_request", "credits_needed")
        expect_error({**base, "credits_needed": "5"}, "invalid_simulate_request", "credits_needed")
        expect_error({**base, "credits_needed": 5, "provider_id": ""}, "invalid_simulate_request", "provider_id")
        expect_error({**base, "wallet_id": "w"}, "invalid_simulate_request", "wallet_id")
        # 缺账本表 / 缺积分包表
        for table in ("provider_credit_ledger", "provider_credit_packs"):
            broken = Path(self.tmp.name) / f"no-{table}.db"
            AuthStore(broken).initialize()
            conn = sqlite3.connect(broken)
            conn.execute(f"DROP TABLE {table}")
            conn.commit()
            conn.close()
            with self.assertRaises(pricing_simulate.SimulateError) as ctx:
                pricing_simulate.simulate(str(broken), str(self.registry), {**base, "credits_needed": 10, "wallet_id": "w-glm"})
            self.assertEqual(ctx.exception.code, "pricing_not_ready")
            self.assertEqual(ctx.exception.status, 503)
        # 零扣减：返回余额快照且不写账本
        before = self.counts()
        zero = self.simulate({**base, "credits_needed": 0, "wallet_id": "w-glm"})
        self.assertEqual(zero["credits"]["covered"], 0)
        self.assertEqual(zero["credits"]["shortfall"], 0)
        self.assertEqual(zero["credits"]["balances_before"]["available_credits"], 40000)
        self.assertEqual(self.counts(), before)


class CreditToolTests(CreditTestBase):
    def test_tool_declared_permissions_form_and_a2ui(self):
        self.assertIn("list_credit_packs", [item["name"] for item in chat_tools.DECLARATIONS])
        self.assertEqual(chat_tools.dispatch("list_credit_packs", {})["ok"], False)
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat._tool_allowed(role, "list_credit_packs", {}), role)
        for role in ("platform_admin", "cost_admin"):
            self.assertTrue(chat._tool_allowed(role, "propose_credit_pack_publish", {}), role)
        for role in ("ops", "internal_readonly"):
            self.assertFalse(chat._tool_allowed(role, "propose_credit_pack_publish", {}), role)
            denied = chat.run_tool("propose_credit_pack_publish", {"id": "glm-booster-10000"}, role=role)
            self.assertFalse(denied.get("ok"))
            self.assertIn("没有该工具权限", denied.get("error", ""))
        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "list_credit_packs",
            {
                "ok": True,
                "packs": [
                    {
                        "id": "glm-booster-10000", "version": 1, "provider_id": "zhipu",
                        "provider_name": "智谱 GLM", "kind": "pack", "name": "GLM 加油包 10,000 积分",
                        "currency": "CNY", "credits_json": {"mode": "fixed", "credits": 10000},
                        "validity_json": {"months": 2},
                        "limits_json": {"max_purchases_per_month": 3},
                        "refund_json": {"refundable": True},
                        "effective_from": "2026-12-01T00:00:00Z", "effective_to": None, "state": "active",
                    }
                ],
            },
            "p",
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(blocks[0]["title"], "积分包与充值目录")
        self.assertEqual(blocks[0]["rows"][0][0], "glm-booster-10000")
        self.assertEqual(blocks[0]["rows"][0][3], "固定积分包")
        self.assertIn("10000 积分", blocks[0]["rows"][0][5])
        self.assertEqual(blocks[0]["rows"][0][6], "2 个月")
        self.assertIn("每月 3 个", blocks[0]["rows"][0][7])
        self.assertEqual(blocks[0]["rows"][0][-1], "生效中")

        fields = [field["name"] for field in chat_write.form_spec("credit_pack_publish", {})["fields"]]
        self.assertEqual(
            fields,
            ["id", "provider_id", "kind", "name", "currency", "price_json", "credits_json",
             "validity_json", "limits_json", "eligibility_json", "application_json", "refund_json",
             "effective_from", "effective_to", "note"],
        )
        base = {
            "id": "glm-booster-10000", "provider_id": "zhipu", "kind": "pack",
            "name": "GLM 加油包 10,000 积分", "currency": "CNY", "price_json": "{}",
            "credits_json": '{"mode": "fixed", "credits": 10000}',
            "validity_json": '{"months": 2}', "limits_json": '{"max_purchases_per_month": 3}',
            "eligibility_json": '{"usable_only_with_active_plan": true}',
            "application_json": '{"exempt_overage": true}',
            "refund_json": '{"refundable": true, "unused_only": true, "before_expiry_only": true}',
            "effective_from": "2026-12-01T00:00:00Z", "effective_to": "", "note": "GLM",
        }
        self.assertEqual(chat_write.validate_values("credit_pack_publish", base), [])
        for key, value in [
            ("id", "Bad Id"), ("provider_id", "Bad Provider"), ("name", "x" * 129),
            ("price_json", "{bad"), ("credits_json", "{bad"), ("credits_json", '{"mode": "fixed"}'),
            ("validity_json", "{}"), ("limits_json", '{"max_purchases_per_day": -1}'),
            ("eligibility_json", '{"requires_active_plan": "yes"}'),
            ("application_json", '{"priority": 200000}'), ("refund_json", '{"refundable": "yes"}'),
            ("effective_from", "bad-time"), ("effective_to", "bad-end"), ("note", "x" * 257),
        ]:
            bad = dict(base)
            bad[key] = value
            self.assertNotEqual(chat_write.validate_values("credit_pack_publish", bad), [], (key, value))

        self.seed_catalog()
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            result = chat_tools.dispatch("list_credit_packs", {"kind": "extra_usage"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["packs"][0]["id"], "kimi-extra-usage")
            self.assertEqual(result["packs"][0]["provider_name"], "Kimi")
            self.assertEqual(result["packs"][0]["credits_json"], {"mode": "api_price"})
            self.assertEqual(chat_tools.dispatch("list_credit_packs", {"id": "no-such-pack"})["total"], 0)

            proposed = chat_write.propose("credit_pack_publish", {
                "id": "new-pack", "provider_id": "zhipu", "kind": "pack", "name": "新积分包",
                "currency": "CNY", "effective_from": "2027-01-01T00:00:00+08:00",
            })
            self.assertTrue(proposed["ok"], proposed)
            prefills = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
            self.assertEqual(prefills["kind"], "pack")
            self.assertEqual(prefills["currency"], "CNY")
            self.assertIn('"mode": "fixed"', prefills["credits_json"])
            self.assertIn("never_expires", prefills["validity_json"])
            self.assertEqual(proposed["form"]["action"], "plan_credit_pack_publish")
            with_proposal = chat_write.propose("credit_pack_publish", {
                "id": "new-pack", "provider_id": "zhipu", "kind": "pack", "name": "新积分包",
                "currency": "CNY", "effective_from": "2027-01-01T00:00:00+08:00",
                "proposal_id": "tp_pack_1",
            })
            self.assertTrue(with_proposal["ok"], with_proposal)
            self.assertEqual(with_proposal["defaults"].get("proposal_id"), "tp_pack_1")
            self.assertNotIn("proposal_id", [f["name"] for f in with_proposal["form"]["fields"]])

            existing = chat_write.propose("credit_pack_publish", {"id": "glm-booster-10000", "effective_from": "2027-01-01T00:00:00Z"})
            self.assertTrue(existing["ok"], existing)
            ex = {field["name"]: field.get("value") for field in existing["form"]["fields"]}
            self.assertEqual(ex["name"], "GLM 加油包 10000 积分")
            self.assertEqual(ex["provider_id"], "zhipu")
            self.assertEqual(ex["kind"], "pack")
            self.assertIn('"credits": 10000', ex["credits_json"])
            self.assertIn('"exempt_overage": true', ex["application_json"])
            self.assertIn("textarea", [f.get("type") for f in existing["form"]["fields"] if f["name"] == "credits_json"])


if __name__ == "__main__":
    unittest.main()
