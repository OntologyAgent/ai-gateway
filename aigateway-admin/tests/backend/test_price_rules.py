"""V1.2 WP1：价格规则集 price_rule.publish 与列表 / 详情 / 版本历史接口测试。"""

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
from server.auth.store import AuthStore
from server.auth.permissions import (
    action_for_op,
    classify_route,
)


BASE = {
    "id": "ds-flash", "version": 1, "provider_id": "deepseek", "model": "deepseek-flash",
    "native_format": "anthropic_messages", "currency": "USD",
    "input_price_micros": 300000, "output_price_micros": 1200000,
    "cache_read_price_micros": 6000, "cache_write_price_micros": 15000,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
    "note": None, "created_at": "2026-01-01T00:00:00Z", "change_id": "chg-base",
}

RULE_JSON = {
    "include_base_price": True,
    "modifiers": [{
        "id": "offpeak", "effect": "multiply", "params": {"numerator": 1, "denominator": 2},
        "when": {"time_window": {"timezone": "Asia/Shanghai", "start": "22:00", "end": "06:00"}},
    }],
}


def rule_op(**overrides):
    op = {
        "op": "price_rule.publish", "id": "ds-peak-rule",
        "provider_id": "deepseek", "model": "deepseek-flash",
        "native_format": "anthropic_messages", "currency": "USD",
        "effective_from": "2026-12-01T08:00:00+08:00",
        "base_price_id": "ds-flash", "pricing_model_type": "rule_set",
        "rule_json": RULE_JSON, "note": "峰谷规则",
    }
    op.update(overrides)
    return op


class RuleTestBase(unittest.TestCase):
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
        self.insert_price(BASE)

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

    def apply(self, ops, change_id="c_rule_1", reason="规则发布测试"):
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": reason, "ops": ops}
        return pricing.apply_price_change(doc, str(self.admin), str(self.registry))


class RulePublishTests(RuleTestBase):
    def test_publish_v1_v2_versioning_history_and_audit(self):
        code, report, detail = pricing.plan_price_change(
            [rule_op()], "c_rule_1", str(self.admin), str(self.registry)
        )
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        self.assertFalse(report["reload_required"])
        change = report["changes"][0]
        self.assertEqual(change["op"], "price_rule.publish")
        self.assertEqual(change["id"], "ds-peak-rule@v1")
        after = change["after"]
        self.assertEqual(after["version"], 1)
        self.assertEqual(after["effective_from"], "2026-12-01T00:00:00Z")
        self.assertEqual(after["base_price_id"], "ds-flash")
        self.assertEqual(after["pricing_model_type"], "rule_set")
        self.assertEqual(after["rule_json"], RULE_JSON)
        self.assertIsNone(after.get("closed_previous_version"))

        code, report, detail = self.apply([rule_op()])
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        rows = pricing.list_price_rules(str(self.admin), str(self.registry), now=1797400000.0)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], "ds-peak-rule")
        self.assertEqual(row["version"], 1)
        self.assertEqual(row["provider_name"], "DeepSeek")
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["rule_json"], RULE_JSON)
        self.assertEqual(row["note"], "峰谷规则")

        # v2 自动关闭 v1
        op2_rule = {
            "include_base_price": True,
            "modifiers": [{"id": "promo", "effect": "multiply", "params": {"factor": "0.75"}}],
        }
        op2 = rule_op(effective_from="2027-01-01T00:00:00Z", rule_json=op2_rule, note="第二版")
        code, report, detail = self.apply([op2], change_id="c_rule_2", reason="规则调价")
        self.assertEqual(code, 0, detail)
        assert report is not None
        after2 = report["changes"][0]["after"]
        self.assertEqual(after2["version"], 2)
        self.assertEqual(after2["closed_previous_version"], 1)
        self.assertEqual(after2["closed_previous_effective_to"], "2027-01-01T00:00:00Z")

        at_2027 = 1819756800.0  # 2027-09-01 附近
        rows = pricing.list_price_rules(str(self.admin), str(self.registry), now=at_2027)
        by_version = {row["version"]: row for row in rows}
        self.assertEqual(by_version[1]["effective_to"], "2027-01-01T00:00:00Z")
        self.assertEqual(by_version[1]["state"], "expired")
        self.assertEqual(by_version[1]["rule_json"], RULE_JSON)
        self.assertEqual(by_version[2]["state"], "active")
        self.assertEqual(by_version[2]["rule_json"], op2_rule)

        self.assertEqual(len(pricing.list_price_rules(str(self.admin), str(self.registry), id_filter="ds-peak-rule")), 2)
        self.assertEqual(len(pricing.list_price_rules(str(self.admin), str(self.registry), model_filter="deepseek-flash")), 2)
        self.assertEqual(len(pricing.list_price_rules(str(self.admin), str(self.registry), model_filter="other")), 0)
        self.assertEqual(len(pricing.list_price_rules(str(self.admin), str(self.registry), provider_id_filter="deepseek")), 2)
        self.assertEqual(len(pricing.list_price_rules(str(self.admin), str(self.registry), provider_id_filter="")), 0)
        limited = pricing.list_price_rules(str(self.admin), str(self.registry), limit=1)
        self.assertEqual([item["version"] for item in limited], [2])

        history = pricing.list_price_rule_versions(
            str(self.admin), str(self.registry), "ds-peak-rule", now=at_2027
        )
        self.assertEqual([item["version"] for item in history], [2, 1])
        self.assertEqual([item["state"] for item in history], ["active", "expired"])

        # 详情缺省选当前生效版本；可指定 version
        default_detail = pricing.get_price_rule(
            str(self.admin), str(self.registry), "ds-peak-rule", now=at_2027
        )
        assert default_detail is not None
        self.assertEqual(default_detail["version"], 2)
        old_detail = pricing.get_price_rule(
            str(self.admin), str(self.registry), "ds-peak-rule", version=1, now=at_2027
        )
        assert old_detail is not None
        self.assertEqual(old_detail["version"], 1)
        self.assertEqual(old_detail["state"], "expired")
        self.assertIsNone(pricing.get_price_rule(
            str(self.admin), str(self.registry), "ds-peak-rule", version=99
        ))
        self.assertIsNone(pricing.get_price_rule(
            str(self.admin), str(self.registry), "no-such-rule"
        ))
        self.assertEqual(pricing.list_price_rule_versions(
            str(self.admin), str(self.registry), "no-such-rule"
        ), [])

        # 审计写 pricing_changes，op 为 price_rule.publish
        changes = pricing.pricing_changes(str(self.admin), limit=10)
        self.assertEqual(len(changes), 2)
        self.assertEqual(changes[0]["category"], "price")
        self.assertEqual(changes[0]["result"], "applied")
        self.assertEqual(changes[0]["ops"][0]["op"], "price_rule.publish")
        self.assertEqual(changes[0]["changes"][0]["after"]["version"], 2)

    def test_publish_validation_and_version_conflicts(self):
        self.assertEqual(self.apply([rule_op()], change_id="c_seed")[0], 0)
        # 第二版显式结束时间
        code, report, detail = self.apply([rule_op(
            effective_from="2027-01-01T00:00:00Z", effective_to="2027-12-01T00:00:00Z",
        )], change_id="c_v2")
        self.assertEqual(code, 0, detail)

        bad_cases = [
            (rule_op(effective_from="2027-01-01T00:00:00Z"), "不能早于或等于最近版本"),
            (rule_op(effective_from="2027-06-01T00:00:00Z"), "重叠"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", model="other-model"), "建好后不可修改"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", provider_id=""), "建好后不可修改"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", native_format=""), "建好后不可修改"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", currency="CNY"), "建好后不可修改"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", effective_to="2028-01-01T00:00:00Z"), "生效止必须晚于生效起"),
            (rule_op(effective_from="bad-time"), "生效起时间不合法"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", effective_to="bad-end"), "生效止时间不合法"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", pricing_model_type="no_such_type"), "未知定价模型类型"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", rule_json={
                "components": [{"meter": "input_tokens", "primitive": "nope", "params": {}}],
            }), "未知原语"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", rule_json={
                "components": [{"meter": "input_tokens", "primitive": "cel_expression", "params": {"expression": "1 +"}}],
            }), "编译失败"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", rule_json={
                "components": [{"meter": "input_tokens", "primitive": "unit", "params": {"unit_size": 1, "price_micros": 1},
                                "when": {"time_window": {"timezone": "No/Such"}}}],
            }), "时区不存在"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", base_price_id="no-such-price"), "基础价格条目不存在"),
            (rule_op(effective_from="2028-01-01T00:00:00Z", model="other-model", id="rule-2", base_price_id="ds-flash"), "适用范围或币种与规则不一致"),
            (rule_op(id="Bad Id"), "价格规则编号非法"),
            (rule_op(model=""), "模型名不能为空"),
            (rule_op(native_format="bogus"), "协议面非法"),
            (rule_op(currency="EUR"), "币种不支持"),
            (rule_op(note="x" * 257), "备注最长"),
            (rule_op(rule_json={"bad": "x" * 70000}), "超过上限"),
        ]
        for index, (op, fragment) in enumerate(bad_cases):
            with self.subTest(index=index, fragment=fragment):
                code, report, detail = pricing.plan_price_change(
                    [op], f"c_bad_{index}", str(self.admin), str(self.registry)
                )
                if report is None:
                    self.fail(f"{fragment} 应返回报告：{detail}")
                self.assertFalse(report["ok"], report)
                if fragment == "未知定价模型类型":
                    joined = "；".join(report["errors"])
                    self.assertIn(fragment, joined)
                else:
                    joined = "；".join(report["errors"])
                    self.assertIn(fragment, joined)

    def test_shape_errors_rejected_as_documents(self):
        doc_cases = [
            ("未知字段", rule_op(extra=1)),
            ("未知操作", {"op": "price_rule.delete", "id": "x"}),
            ("rule_json 必须是 JSON 对象", rule_op(rule_json=["not-object"])),
            ("缺少字符串字段：model", rule_op(model=None)),
            ("字段 note 必须是字符串", rule_op(note=123)),
        ]
        for fragment, op in doc_cases:
            with self.subTest(fragment=fragment):
                code, report, detail = pricing.plan_price_change(
                    [op], "c_doc", str(self.admin), str(self.registry)
                )
                self.assertEqual(code, 2)
                self.assertIsNone(report)
                self.assertIn(fragment, detail or "")

    def test_duplicate_rule_in_one_document_rejected(self):
        code, report, detail = pricing.plan_price_change(
            [rule_op(), rule_op(effective_from="2027-01-01T00:00:00Z")],
            "c_dup", str(self.admin), str(self.registry),
        )
        self.assertEqual(code, 2)
        assert report is not None
        self.assertFalse(report["ok"])
        self.assertTrue(any("只能发布一次" in item for item in report["errors"]), report["errors"])

    def test_mixed_document_price_and_rule_rolls_out_together(self):
        new_price = {
            "op": "price.publish", "id": "new-price", "provider_id": "deepseek",
            "model": "new-model", "native_format": "anthropic_messages", "currency": "USD",
            "input_price_micros": 100000, "output_price_micros": 200000,
            "cache_read_price_micros": 10000, "effective_from": "2026-12-01T00:00:00Z",
        }
        new_rule = rule_op(
            id="new-rule", model="new-model", base_price_id="new-price",
            effective_from="2026-12-01T00:00:00Z",
            rule_json={"include_base_price": True},
        )
        code, report, detail = self.apply([new_price, new_rule], change_id="c_mixed")
        self.assertEqual(code, 0, detail)
        assert report is not None
        self.assertTrue(report["ok"])
        self.assertEqual([c["op"] for c in report["changes"]], ["price.publish", "price_rule.publish"])
        prices = pricing.list_prices(str(self.admin), str(self.registry), id_filter="new-price")
        self.assertEqual(len(prices), 1)
        rules = pricing.list_price_rules(str(self.admin), str(self.registry), id_filter="new-rule")
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["base_price_id"], "new-price")

    def test_read_guards_and_corrupt_rule_json(self):
        missing_admin = Path(self.tmp.name) / "missing.db"
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_price_rules(str(missing_admin), str(self.registry))
        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_price_rules(str(empty), str(self.registry))
        # 管理库有表但存了坏 JSON：读取失败关闭
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO price_rules (id, version, provider_id, model, native_format, currency,"
            " effective_from, effective_to, base_price_id, pricing_model_type, rule_json, note, created_at, change_id)"
            " VALUES ('broken', 1, '', 'm', '', 'USD', '2026-01-01T00:00:00Z', NULL, NULL, 'rule_set', '{bad', NULL, '2026-01-01T00:00:00Z', 'chg')"
        )
        conn.commit()
        conn.close()
        with self.assertRaises(pricing.PricingNotReady):
            pricing.list_price_rules(str(self.admin), str(self.registry))

    def test_simulation_reads_published_rule(self):
        from server.pricing import simulate as sim
        code, report, detail = self.apply([rule_op()], change_id="c_sim")
        self.assertEqual(code, 0, detail)
        # 上海 23:00：非峰时 1/2；基础价 input 1000 tokens = 300 micros → 150
        result = sim.simulate(
            str(self.admin), str(self.registry),
            {
                "provider_id": "deepseek", "model": "deepseek-flash",
                "native_format": "anthropic_messages", "ts": "2026-12-16T15:00:00Z",
                "usage": {"input_tokens": 1000}, "rule_id": "ds-peak-rule",
            },
        )
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["total_micros"], 150)
        self.assertEqual(result["rule"]["id"], "ds-peak-rule")
        self.assertEqual(result["rule"]["version"], 1)
        self.assertEqual(result["base_price"]["id"], "ds-flash")

    def test_permissions_and_routes(self):
        self.assertEqual(action_for_op("price_rule.publish"), "price.write")
        self.assertEqual(classify_route("GET", "/api/pricing/rules"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/rules/ds-peak-rule"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/rules/ds-peak-rule/versions"), ("action", "config.read"))
        self.assertEqual(classify_route("POST", "/api/pricing/rules"), None)


class RuleToolTests(RuleTestBase):
    def test_tool_declared_permissions_and_a2ui_table(self):
        self.assertIn("list_price_rules", [item["name"] for item in chat_tools.DECLARATIONS])
        self.assertEqual(chat_tools.dispatch("list_price_rules", {})["ok"], False)  # 未接管理库
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat._tool_allowed(role, "list_price_rules", {}), role)
        for role in ("platform_admin", "cost_admin"):
            self.assertTrue(chat._tool_allowed(role, "propose_price_rule_publish", {}), role)
        for role in ("ops", "internal_readonly"):
            self.assertFalse(chat._tool_allowed(role, "propose_price_rule_publish", {}), role)
            denied = chat.run_tool("propose_price_rule_publish", {"id": "ds-peak-rule"}, role=role)
            self.assertFalse(denied.get("ok"))
            self.assertIn("没有该工具权限", denied.get("error", ""))
        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "list_price_rules",
            {
                "ok": True,
                "rules": [
                    {
                        "id": "ds-peak-rule", "version": 2, "provider_id": "deepseek",
                        "provider_name": "DeepSeek", "model": "deepseek-flash",
                        "native_format": "anthropic_messages", "currency": "USD",
                        "pricing_model_type": "rule_set", "base_price_id": "ds-flash",
                        "effective_from": "2027-01-01T00:00:00Z", "effective_to": None,
                        "state": "scheduled",
                    }
                ],
            },
            "p",
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(blocks[0]["columns"], ["编号", "版本", "模型", "服务商", "协议面", "币种", "规则类型", "基础价", "生效期", "状态"])
        row = blocks[0]["rows"][0]
        self.assertEqual(row[0], "ds-peak-rule")
        self.assertEqual(row[1], "v2")
        self.assertEqual(row[3], "DeepSeek")
        self.assertEqual(row[5], "USD")
        self.assertEqual(row[6], "组合规则集")
        self.assertEqual(row[7], "ds-flash")
        self.assertEqual(row[9], "待生效")

    def test_form_prefill_and_validation(self):
        fields = chat_write.form_spec("price_rule_publish", {})["fields"]
        self.assertEqual(
            [field["name"] for field in fields],
            [
                "id", "provider_id", "model", "native_format", "currency",
                "effective_from", "effective_to", "base_price_id",
                "pricing_model_type", "rule_json", "note",
            ],
        )
        rule_field = next(field for field in fields if field["name"] == "rule_json")
        self.assertEqual(rule_field["type"], "textarea")
        base = {
            "id": "ds-peak-rule", "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "USD",
            "pricing_model_type": "rule_set", "rule_json": json.dumps(RULE_JSON),
            "effective_from": "2027-01-01T00:00:00+08:00", "effective_to": "",
            "base_price_id": "ds-flash", "note": "",
        }
        self.assertEqual(chat_write.validate_values("price_rule_publish", base), [])
        for key, value in [
            ("rule_json", "{bad"),
            ("rule_json", "[]"),
            ("rule_json", json.dumps({"include_base_price": "yes"})),
            ("pricing_model_type", "bogus"),
            ("currency", "EUR"),
            ("effective_from", "2027-01-01 00:00:00"),
            ("effective_to", "2026-12-31T00:00:00Z"),
            ("base_price_id", "Bad Id"),
            ("id", "Bad Id"),
        ]:
            bad = dict(base)
            bad[key] = value
            self.assertNotEqual(chat_write.validate_values("price_rule_publish", bad), [], (key, value))
        # 新规则未给 rule_json 时预填一份最小合法骨架
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            proposed = chat_write.propose("price_rule_publish", {"id": "new-rule", "model": "m"})
        self.assertTrue(proposed["ok"], proposed)
        prefills = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
        self.assertEqual(json.loads(prefills["rule_json"]), {"include_base_price": True})
        self.assertEqual(prefills["pricing_model_type"], "rule_set")

    def test_tool_lists_and_prefills_published_rule(self):
        code, report, detail = self.apply([rule_op()], change_id="c_tool_1")
        self.assertEqual(code, 0, detail)
        with mock.patch.object(main, "ADMIN_DB", str(self.admin)), mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            result = chat_tools.dispatch("list_price_rules", {"id": "ds-peak-rule"})
            rows = result.get("rules", [])
            self.assertTrue(result.get("ok"), result)
            self.assertEqual(result.get("total"), 1)
            self.assertEqual(rows[0]["version"], 1)
            self.assertEqual(rows[0]["provider_name"], "DeepSeek")
            self.assertEqual(rows[0]["rule_json"], RULE_JSON)
            self.assertEqual(rows[0]["state"], "active")
            self.assertEqual(chat_tools.dispatch("list_price_rules", {"model": "other"})["total"], 0)
            self.assertEqual(chat_tools.dispatch("list_price_rules", {"provider_id": "deepseek"})["total"], 1)
            proposed = chat_write.propose("price_rule_publish", {"id": "ds-peak-rule"})
            self.assertTrue(proposed["ok"], proposed)
            prefills = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
            self.assertEqual(prefills["provider_id"], "deepseek")
            self.assertEqual(prefills["model"], "deepseek-flash")
            self.assertEqual(prefills["native_format"], "anthropic_messages")
            self.assertEqual(prefills["base_price_id"], "ds-flash")
            self.assertEqual(json.loads(prefills["rule_json"]), RULE_JSON)


if __name__ == "__main__":
    unittest.main()
