"""V1.2 WP0：定价原语引擎、CEL 与插件机制的单元测试。"""

from __future__ import annotations

import unittest
from fractions import Fraction

from server.pricing import cel as pricing_cel
from server.pricing import engine as engine


TS = "2026-12-16T08:00:00Z"  # 星期三 16:00 上海


def base_price(**overrides):
    row = {
        "id": "ds-flash", "version": 1, "provider_id": "deepseek",
        "model": "deepseek-flash", "native_format": "anthropic_messages",
        "currency": "USD", "input_price_micros": 300000,
        "output_price_micros": 1200000, "cache_read_price_micros": 6000,
        "cache_write_price_micros": 15000,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
    }
    row.update(overrides)
    return row


def eval_rule(rule, meters=None, context=None, ts=TS, base=None, currency="USD", model_type="rule_set"):
    return engine.evaluate_rule_document(
        model_type, rule,
        meters={"input_tokens": 1000} if meters is None else meters,
        context={} if context is None else context,
        event_time=ts, base_price=base, currency=currency,
    )


def component(meter, primitive, params, **extra):
    item = {"id": extra.pop("id", f"{meter}_comp"), "meter": meter, "primitive": primitive, "params": params}
    item.update(extra)
    return item


class CelTests(unittest.TestCase):
    def test_compile_and_evaluate_arithmetic_and_variables(self):
        result = pricing_cel.evaluate_expression(
            "meters.input_tokens * 2 + context.n",
            {"meters": {"input_tokens": 5}, "context": {"n": 3}},
        )
        self.assertEqual(result, Fraction(13, 1))

    def test_bad_syntax_fails_closed(self):
        with self.assertRaises(pricing_cel.CelCompileError):
            pricing_cel.evaluate_expression("1 +", {})
        with self.assertRaises(pricing_cel.CelCompileError):
            pricing_cel.validate_expression_text("")
        with self.assertRaises(pricing_cel.CelCompileError):
            pricing_cel.validate_expression_text("x" * 2001)

    def test_unknown_names_and_io_functions_fail_closed(self):
        for expression in (
            "missing_var + 1",
            "__import__('os')",
            "open('/etc/passwd')",
            "exec('1')",
        ):
            with self.subTest(expression=expression):
                with self.assertRaises(pricing_cel.CelEvalError):
                    pricing_cel.evaluate_expression(expression, {"meters": {"input_tokens": 1}})

    def test_division_by_zero_and_non_numeric_results_fail_closed(self):
        for expression in ("1 / 0", "'text'", "true", "[1, 2]"):
            with self.subTest(expression=expression):
                with self.assertRaises(pricing_cel.CelEvalError):
                    pricing_cel.evaluate_expression(expression, {})


class PrimitiveTests(unittest.TestCase):
    def test_unit_and_half_up_rounding(self):
        rule = {"components": [component("input_tokens", "unit", {"unit_size": 1000000, "price_micros": 300000})]}
        result = eval_rule(rule, meters={"input_tokens": 1000})
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["total_micros"], 300)
        self.assertEqual(result["lines"][0]["unit_price_micros"], 300000)
        self.assertEqual(result["lines"][0]["price_tag"], "rule:input_tokens_comp")
        # 0.5 个最小货币单位按四舍五入进 1
        half = eval_rule(
            {"components": [component("requests", "unit", {"unit_size": 2, "price_micros": 1})]},
            meters={"requests": 1},
        )
        self.assertEqual(half["total_micros"], 1)

    def test_tiered_graduated(self):
        params = {"tiers": [
            {"up_to": 1000, "unit_size": 1, "price_micros": 2},
            {"up_to": 3000, "unit_size": 1, "price_micros": 1},
            {"up_to": None, "unit_size": 1, "price_micros": 0},
        ]}
        result = eval_rule({"components": [component("input_tokens", "tiered_graduated", params)]}, meters={"input_tokens": 1500})
        self.assertEqual(result["total_micros"], 2500)
        self.assertEqual(result["lines"][0]["trace"][0]["bands"][0]["quantity"], 1000)
        self.assertEqual(result["lines"][0]["trace"][0]["bands"][1]["quantity"], 500)

    def test_tiered_volume_and_bulk_alias(self):
        params = {"tiers": [
            {"up_to": 1000, "unit_size": 1, "price_micros": 2},
            {"up_to": None, "unit_size": 1, "price_micros": 1},
        ]}
        for primitive in ("tiered_volume", "bulk"):
            with self.subTest(primitive=primitive):
                small = eval_rule({"components": [component("input_tokens", primitive, params)]}, meters={"input_tokens": 1000})
                big = eval_rule({"components": [component("input_tokens", primitive, params)]}, meters={"input_tokens": 1500})
                self.assertEqual(small["total_micros"], 2000)
                self.assertEqual(big["total_micros"], 1500)
                self.assertEqual(big["lines"][0]["trace"][0]["tier_index"], 1)

    def test_package(self):
        params = {"package_size": 1000, "price_micros": 500}
        result = eval_rule({"components": [component("ocr_pages", "package", params)]}, meters={"ocr_pages": 1001})
        self.assertEqual(result["total_micros"], 1000)
        self.assertEqual(result["lines"][0]["trace"][0]["packages"], 2)
        zero = eval_rule({"components": [component("ocr_pages", "package", params)]}, meters={"ocr_pages": 0})
        self.assertEqual(zero["total_micros"], 0)
        self.assertEqual(zero["lines"][0]["amount_micros"], 0)

    def test_percentage_component_on_subtotal(self):
        base = base_price()
        rule = {
            "include_base_price": True,
            "components": [component("platform_fee", "percentage", {"percent": "5.5", "basis": {"kind": "subtotal"}})],
        }
        result = eval_rule(rule, meters={"input_tokens": 1000}, base=base)
        # 基础价 300 micros，5.5% = 16.5 → 17
        self.assertEqual(result["total_micros"], 317)
        fee_line = [line for line in result["lines"] if line["meter"] == "platform_fee"][0]
        self.assertEqual(fee_line["amount_micros"], 17)
        self.assertEqual(fee_line["basis_micros"], 300)

    def test_percentage_meter_and_field_basis(self):
        rule = {
            "components": [
                component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1000}),
                component("fee_by_meter", "percentage", {"percent": 10, "basis": {"kind": "meter", "meter": "input_tokens"}}),
                component("fee_by_field", "percentage", {"percent": 5, "basis": {"kind": "field", "path": "context.base_micros"}}),
            ],
        }
        result = eval_rule(rule, meters={"input_tokens": 1}, context={"base_micros": 200})
        amounts = {line["meter"]: line["amount_micros"] for line in result["lines"]}
        self.assertEqual(amounts["input_tokens"], 1000)
        self.assertEqual(amounts["fee_by_meter"], 100)
        self.assertEqual(amounts["fee_by_field"], 10)

    def test_dimensional_matrix(self):
        params = {
            "dimensions": ["context.service_tier", "context.region"],
            "rows": [
                {"match": {"context.service_tier": "standard", "context.region": "us"}, "unit_size": 1000000, "price_micros": 100000},
                {"match": {"context.service_tier": "priority", "context.region": "us"}, "unit_size": 1000000, "price_micros": 300000},
            ],
        }
        rule = {"components": [component("input_tokens", "dimensional_matrix", params)]}
        result = eval_rule(rule, meters={"input_tokens": 1000}, context={"service_tier": "priority", "region": "us"})
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["total_micros"], 300)
        miss = eval_rule(rule, meters={"input_tokens": 1000}, context={"service_tier": "priority", "region": "eu"})
        self.assertEqual(miss["status"], "unpriced")
        self.assertIsNone(miss["total_micros"])
        self.assertIsNone(miss["lines"][0]["amount_micros"])

    def test_allowance_and_free(self):
        rule = {"components": [
            component("videos", "allowance", {"free_quantity": 2, "unit_size": 1, "price_micros": 100}, id="videos_allowance"),
            component("free_model", "free", {}, id="free_model"),
        ]}
        result = eval_rule(rule, meters={"videos": 5, "free_model": 1})
        amounts = {line["meter"]: line["amount_micros"] for line in result["lines"]}
        self.assertEqual(amounts["videos"], 300)
        self.assertEqual(amounts["free_model"], 0)
        self.assertEqual(result["total_micros"], 300)
        self.assertEqual(result["status"], "priced")

    def test_fixed_fee(self):
        rule = {"components": [
            component("requests", "fixed_fee", {"amount_micros": 500}),
            component("tool_calls", "fixed_fee", {"amount_micros": 200}),
        ]}
        result = eval_rule(rule, meters={"requests": 1, "tool_calls": 3})
        amounts = {line["meter"]: line["amount_micros"] for line in result["lines"]}
        self.assertEqual(amounts["requests"], 500)
        self.assertEqual(amounts["tool_calls"], 600)
        self.assertEqual(result["total_micros"], 1100)

    def test_cel_expression_primitive(self):
        rule = {"components": [component("input_tokens", "cel_expression", {"expression": "meters.input_tokens * 2 + context.offset"})]}
        result = eval_rule(rule, meters={"input_tokens": 100}, context={"offset": 5})
        self.assertEqual(result["total_micros"], 205)
        bad = {"components": [component("input_tokens", "cel_expression", {"expression": "1 / context.zero"})]}
        with self.assertRaises(engine.PricingConfigError):
            eval_rule(bad, meters={"input_tokens": 1}, context={"zero": 0})


class ConditionTests(unittest.TestCase):
    def test_boolean_and_comparison_predicates(self):
        fields = {"context.tier": "pro", "context.n": 10, "meters.input_tokens": 500}
        cases = [
            ({"field": "context.tier", "op": "eq", "value": "pro"}, True),
            ({"field": "context.tier", "op": "ne", "value": "free"}, True),
            ({"field": "context.tier", "op": "in", "values": ["pro", "max"]}, True),
            ({"field": "context.tier", "op": "not_in", "values": ["free"]}, True),
            ({"field": "context.n", "op": "gte", "value": 10}, True),
            ({"field": "context.n", "op": "gt", "value": 10}, False),
            ({"field": "context.n", "op": "lt", "value": 11}, True),
            ({"field": "meters.input_tokens", "op": "lte", "value": 499}, False),
            ({"field": "context.missing", "op": "eq", "value": "x"}, False),
            ({"all": [{"field": "context.n", "op": "eq", "value": 10}, {"not": {"field": "context.tier", "op": "eq", "value": "free"}}]}, True),
            ({"any": [{"field": "context.tier", "op": "eq", "value": "free"}, {"field": "context.n", "op": "gte", "value": 10}]}, True),
        ]
        for condition, expected in cases:
            ctx = engine._build_context(
                meters={"input_tokens": 500}, context={"tier": "pro", "n": 10},
                event_time=TS, base_price=None, currency="USD",
            )
            # meters 在 context 中通过 meters 命名空间读取
            self.assertEqual(engine.evaluate_condition(condition, ctx), expected, condition)

    def test_time_window_weekday_holiday_and_cross_midnight(self):
        # 2026-12-16 是星期三；上海时间 23:00（UTC 15:00）落在跨午夜窗口内
        cross = {"time_window": {"timezone": "Asia/Shanghai", "start": "22:00", "end": "06:00"}}
        wed_23 = engine._build_context(meters={"input_tokens": 1}, context={}, event_time="2026-12-16T15:00:00Z", base_price=None, currency="USD")
        wed_12 = engine._build_context(meters={"input_tokens": 1}, context={}, event_time="2026-12-16T04:00:00Z", base_price=None, currency="USD")
        self.assertTrue(engine.evaluate_condition(cross, wed_23))
        self.assertFalse(engine.evaluate_condition(cross, wed_12))
        # 星期四 01:00（UTC 2026-12-16T17:00Z）锚点是星期三
        thu_01 = engine._build_context(meters={"input_tokens": 1}, context={}, event_time="2026-12-16T17:20:00Z", base_price=None, currency="USD")
        self.assertTrue(engine.evaluate_condition(cross, thu_01))
        # 工作日且非节假日
        weekday = {"time_window": {"timezone": "Asia/Shanghai", "days": ["mon", "tue", "wed", "thu", "fri"], "holidays": ["2026-12-16"]}}
        self.assertFalse(engine.evaluate_condition(weekday, wed_12))
        no_holiday = {"time_window": {"timezone": "Asia/Shanghai", "days": ["mon", "tue", "wed", "thu", "fri"]}}
        self.assertTrue(engine.evaluate_condition(no_holiday, wed_12))
        sunday = engine._build_context(meters={"input_tokens": 1}, context={}, event_time="2026-12-20T04:00:00Z", base_price=None, currency="USD")
        self.assertFalse(engine.evaluate_condition(no_holiday, sunday))
        only_date = {"time_window": {"timezone": "UTC", "dates": ["2026-12-20"]}}
        self.assertTrue(engine.evaluate_condition(only_date, sunday))


class ModifierTests(unittest.TestCase):
    def _amount_rule(self, modifiers):
        return {
            "components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1000})],
            "modifiers": modifiers,
        }

    def test_multiply_stack_policies(self):
        def mod(mid, factor, **extra):
            item = {"id": mid, "effect": "multiply", "params": {"factor": factor}}
            item.update(extra)
            return item

        mult = eval_rule(self._amount_rule([
            mod("a", "0.5", stack_group="promo", stack_policy="multiply"),
            mod("b", "0.5", stack_group="promo", stack_policy="multiply"),
        ]), meters={"input_tokens": 1})
        self.assertEqual(mult["total_micros"], 250)

        maxed = eval_rule(self._amount_rule([
            mod("a", "0.5", stack_group="promo", stack_policy="max"),
            mod("b", "0.75", stack_group="promo", stack_policy="max"),
        ]), meters={"input_tokens": 1})
        self.assertEqual(maxed["total_micros"], 750)

        replaced = eval_rule(self._amount_rule([
            mod("b", "0.75", stack_group="promo", stack_policy="replace", priority=2),
            mod("a", "0.5", stack_group="promo", stack_policy="replace", priority=1),
        ]), meters={"input_tokens": 1})
        self.assertEqual(replaced["total_micros"], 750)

        # 两个不同组依次相乘；未分组各自成组也相乘
        two_groups = eval_rule(self._amount_rule([
            mod("a", "0.5", stack_group="g1"),
            mod("b", "0.75", stack_group="g2"),
        ]), meters={"input_tokens": 1})
        self.assertEqual(two_groups["total_micros"], 375)
        ungrouped = eval_rule(self._amount_rule([mod("a", "0.5"), mod("b", "0.75")]), meters={"input_tokens": 1})
        self.assertEqual(ungrouped["total_micros"], 375)

    def test_override_component_add_fixed_percent_exempt_cap(self):
        override = eval_rule({
            "components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1000})],
            "modifiers": [{
                "id": "long_context", "effect": "override_component", "target_meter": "input_tokens",
                "params": {"primitive": "unit", "params": {"unit_size": 1, "price_micros": 2000}},
                "when": {"field": "meters.input_tokens", "op": "gte", "value": 1},
            }],
        }, meters={"input_tokens": 1})
        self.assertEqual(override["total_micros"], 2000)
        self.assertEqual(override["lines"][0]["primitive"], "unit")
        self.assertEqual(override["lines"][0]["unit_price_micros"], 2000)

        added = eval_rule(self._amount_rule([
            {"id": "search_fee", "effect": "add_fixed", "params": {"amount_micros": 500, "meter": "search_fee"}},
        ]), meters={"input_tokens": 1})
        self.assertEqual(added["total_micros"], 1500)
        self.assertIn("modifier:search_fee", added["price_tags"])
        self.assertEqual(len(added["lines"]), 2)

        percent = eval_rule(self._amount_rule([
            {"id": "platform", "effect": "percent_of", "params": {
                "percent": "10", "free_threshold_micros": 200, "min_micros": 50, "meter": "platform_fee",
            }},
        ]), meters={"input_tokens": 1})
        fee = [line for line in percent["lines"] if line["meter"] == "platform_fee"][0]
        self.assertEqual(fee["amount_micros"], 80)
        self.assertEqual(percent["total_micros"], 1080)

        minimum = eval_rule({
            "components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 100})],
            "modifiers": [{"id": "platform_min", "effect": "percent_of", "params": {"percent": "10", "min_micros": 50}}],
        }, meters={"input_tokens": 1})
        fee_min = [line for line in minimum["lines"] if line["meter"] == "percentage_fee"][0]
        self.assertEqual(fee_min["amount_micros"], 50)

        exempt = eval_rule(self._amount_rule([{"id": "waive", "effect": "exempt", "params": {}, "target_meter": "input_tokens"}]),
                           meters={"input_tokens": 1})
        self.assertEqual(exempt["total_micros"], 0)
        self.assertEqual(exempt["lines"][0]["amount_micros"], 0)

        capped = eval_rule(self._amount_rule([{"id": "cap", "effect": "cap", "params": {"max_micros": 400}}]),
                           meters={"input_tokens": 1})
        self.assertEqual(capped["total_micros"], 400)

    def test_modifier_condition_false_is_skipped(self):
        rule = self._amount_rule([{
            "id": "never", "effect": "multiply", "params": {"factor": "0.5"},
            "when": {"field": "context.tier", "op": "eq", "value": "pro"},
        }])
        result = eval_rule(rule, meters={"input_tokens": 1}, context={"tier": "free"})
        self.assertEqual(result["total_micros"], 1000)
        self.assertNotIn("modifier:never", result["price_tags"])

    def test_order_independence(self):
        rule_a = {
            "components": [
                component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1000}, id="c1"),
                component("output_tokens", "unit", {"unit_size": 1, "price_micros": 2000}, id="c2"),
            ],
            "modifiers": [
                {"id": "z", "effect": "multiply", "params": {"factor": "0.5"}, "priority": 2},
                {"id": "a", "effect": "multiply", "params": {"factor": "0.75"}, "priority": 1},
            ],
            "credits": [{"id": "pts", "primitive": "fixed", "params": {"credits": 5}, "priority": 1}],
        }
        rule_b = {
            "components": list(reversed(rule_a["components"])),
            "modifiers": list(reversed(rule_a["modifiers"])),
            "credits": rule_a["credits"],
        }
        result_a = eval_rule(rule_a, meters={"input_tokens": 1, "output_tokens": 1})
        result_b = eval_rule(rule_b, meters={"input_tokens": 1, "output_tokens": 1})
        self.assertEqual(result_a["total_micros"], result_b["total_micros"])
        self.assertEqual(result_a["total_credits"], result_b["total_credits"])
        self.assertEqual(result_a["price_tags"], result_b["price_tags"])


class CreditTests(unittest.TestCase):
    def _rule(self, credits):
        return {
            "components": [
                component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1000}),
                component("requests", "free", {}, id="requests_free"),
            ],
            "credits": credits,
        }

    def test_credit_primitives(self):
        result = eval_rule(self._rule([
            {"id": "factor", "primitive": "cel_expression", "params": {"expression": "total_micros * 3 / 10"}},
            {"id": "equiv", "primitive": "price_equivalent", "params": {"micros_per_credit": 300}},
            {"id": "calls", "primitive": "per_call", "params": {"credits_per_call": 2, "count_meter": "requests"}},
            {"id": "call_default", "primitive": "per_call", "params": {"credits_per_call": 1}},
            {"id": "flat", "primitive": "fixed", "params": {"credits": 7}},
        ]), meters={"input_tokens": 1, "requests": 3})
        credits = {item["id"]: item["credits"] for item in result["credits"]}
        self.assertEqual(credits["factor"], 300)
        self.assertEqual(credits["equiv"], 3)  # 1000/300 = 3.333 → 3
        self.assertEqual(credits["calls"], 6)
        self.assertEqual(credits["call_default"], 1)
        self.assertEqual(credits["flat"], 7)
        self.assertEqual(result["total_credits"], 317)

    def test_credit_expression_failure_and_unpriced_skip(self):
        bad = self._rule([{"id": "bad", "primitive": "cel_expression", "params": {"expression": "0 / context.zero"}}])
        with self.assertRaises(engine.PricingConfigError):
            eval_rule(bad, meters={"input_tokens": 1}, context={"zero": 0})
        unpriced = eval_rule({
            "include_base_price": True,
            "credits": [{"id": "pts", "primitive": "fixed", "params": {"credits": 5}}],
        }, meters={"input_tokens": 1000}, base=None)
        self.assertEqual(unpriced["status"], "unpriced")
        self.assertIsNone(unpriced["total_credits"])
        self.assertEqual(unpriced["credits"], [])


class UnpricedAndValidationTests(unittest.TestCase):
    def test_missing_price_is_unpriced_not_zero(self):
        base = base_price(cache_write_price_micros=None)
        result = eval_rule({"include_base_price": True}, meters={"input_tokens": 100, "cache_write_tokens": 50}, base=base)
        self.assertEqual(result["status"], "unpriced")
        self.assertIsNone(result["total_micros"])
        self.assertIsNone(result["total_credits"])
        self.assertTrue(result["unpriced_reasons"])
        unpriced_lines = [line for line in result["lines"] if line["meter"] == "cache_write_tokens"]
        self.assertTrue(unpriced_lines and unpriced_lines[0]["unpriced"])
        self.assertIsNone(unpriced_lines[0]["amount_micros"])

        missing_base = eval_rule({"include_base_price": True}, meters={"input_tokens": 100}, base=None)
        self.assertEqual(missing_base["status"], "unpriced")
        self.assertIsNone(missing_base["total_micros"])
        self.assertTrue(any("缺少匹配的基础价格条目" in item for item in missing_base["unpriced_reasons"]))

        uncovered = eval_rule({"components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1})]},
                              meters={"input_tokens": 1, "unknown_tool": 2})
        self.assertEqual(uncovered["status"], "unpriced")
        self.assertIsNone(uncovered["total_micros"])
        self.assertTrue(any("unknown_tool" in item for item in uncovered["unpriced_reasons"]))

    def test_self_contained_rule_without_base_price(self):
        result = eval_rule({
            "components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 10})],
        }, meters={"input_tokens": 5})
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["total_micros"], 50)

    def test_invalid_configs_fail_closed(self):
        cases = [
            ("rule_set", {"unknown": 1}, "不认识的字段"),
            ("unknown_type", {}, "未知定价模型类型"),
            ("rule_set", {"components": [{"meter": "x", "primitive": "nope", "params": {}}]}, "未知原语"),
            ("rule_set", {"components": [component("x", "unit", {"unit_size": 0, "price_micros": 1})]}, "unit_size"),
            ("rule_set", {"components": [component("x", "unit", {"unit_size": 1, "price_micros": -1})]}, "price_micros"),
            ("rule_set", {"components": [component("x", "tiered_graduated", {"tiers": [{"up_to": 10, "unit_size": 1, "price_micros": 1}]})]}, "最后一档"),
            ("rule_set", {"components": [component("x", "tiered_volume", {"tiers": [{"up_to": 10, "unit_size": 1, "price_micros": 1}, {"up_to": 5, "unit_size": 1, "price_micros": 1}, {"up_to": None, "unit_size": 1, "price_micros": 1}]})]}, "严格递增"),
            ("rule_set", {"components": [component("x", "package", {"package_size": 0, "price_micros": 1})]}, "package_size"),
            ("rule_set", {"components": [component("x", "percentage", {"percent": 101})]}, "percent"),
            ("rule_set", {"components": [component("x", "dimensional_matrix", {"dimensions": ["context.a"], "rows": [{"match": {"context.b": "x"}, "unit_size": 1, "price_micros": 1}]})]}, "不认识的字段"),
            ("rule_set", {"components": [component("x", "allowance", {"free_quantity": -1, "unit_size": 1, "price_micros": 1})]}, "free_quantity"),
            ("rule_set", {"components": [component("x", "cel_expression", {"expression": "1 +"})]}, "编译失败"),
            ("rule_set", {"modifiers": [{"id": "m1", "effect": "nope", "params": {}}]}, "不认识的修饰效果"),
            ("rule_set", {"modifiers": [{"id": "m1", "effect": "override_component", "params": {"primitive": "unit", "params": {"unit_size": 1, "price_micros": 1}}}]}, "target_meter"),
            ("rule_set", {"modifiers": [{"id": "m1", "effect": "multiply", "params": {"factor": "0.5"}, "stack_group": "g"}] * 1}, None),
            ("rule_set", {"modifiers": [{"id": "m1", "effect": "exempt", "params": {}, "stack_group": "g"}]}, "只适用于 multiply"),
            ("rule_set", {"modifiers": [
                {"id": "m1", "effect": "multiply", "params": {"factor": "0.5"}, "stack_group": "g", "stack_policy": "replace", "priority": 1},
                {"id": "m2", "effect": "multiply", "params": {"factor": "0.6"}, "stack_group": "g", "stack_policy": "replace", "priority": 1},
            ]}, "priority 不能重复"),
            ("rule_set", {"modifiers": [
                {"id": "m1", "effect": "multiply", "params": {"factor": "0.5"}},
                {"id": "m2", "effect": "multiply", "params": {"factor": "0.6"}},
            ], "components": [component("x", "unit", {"unit_size": 1, "price_micros": 1}, id="m2")]}, "编号重复"),
            ("rule_set", {"credits": [{"id": "c1", "primitive": "nope", "params": {}}]}, "不认识的积分原语"),
            ("rule_set", {"credits": [{"id": "c1", "primitive": "cel_expression", "params": {"expression": "1 +"}}]}, "编译失败"),
            ("rule_set", {"components": [component("x", "unit", {"unit_size": 1, "price_micros": 1}, when={"field": "context.a", "op": "nope", "value": 1})]}, "比较符不支持"),
            ("rule_set", {"components": [component("x", "unit", {"unit_size": 1, "price_micros": 1}, when={"time_window": {"timezone": "No/Such"}})]}, "时区不存在"),
            ("rule_set", {"components": [component("x", "unit", {"unit_size": 1, "price_micros": 1}, when={"time_window": {"timezone": "UTC", "start": "01:00"}})]}, "start 与 end"),
            ("rule_set", {"components": [component("x", "unit", {"unit_size": 1, "price_micros": 1}, when={"field": "context.a", "op": "in", "value": 1})]}, "values"),
        ]
        for model_type, rule, fragment in cases:
            if fragment is None:
                continue
            with self.subTest(fragment=fragment):
                with self.assertRaises(engine.PricingConfigError) as ctx:
                    eval_rule(rule, model_type=model_type)
                self.assertIn(fragment, str(ctx.exception))

    def test_invalid_inputs_fail_closed(self):
        rule = {"components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1})]}
        bad_calls = [
            {"meters": {"input_tokens": -1}},
            {"meters": {"input_tokens": True}},
            {"meters": {"bad meter": 1}},
            {"event_time": "2026-12-16 00:00:00"},
            {"context": {"nested": {"x": "y" * 300}}},
            {"currency": "EUR"},
        ]
        for call in bad_calls:
            kwargs = {"meters": {"input_tokens": 1}, "context": {}, "event_time": TS, "currency": "USD"}
            kwargs.update(call)
            with self.subTest(call=call):
                with self.assertRaises(engine.PricingInputError):
                    engine.evaluate_rule_document("rule_set", rule, base_price=None, **kwargs)


class VendorVectorTests(unittest.TestCase):
    def test_deepseek_peak_offpeak_and_holiday(self):
        rule = {
            "include_base_price": True,
            "modifiers": [{
                "id": "deepseek_offpeak", "effect": "multiply", "params": {"numerator": 1, "denominator": 2},
                "when": {"time_window": {"timezone": "Asia/Shanghai", "start": "22:00", "end": "06:00"}},
            }],
        }
        peak = eval_rule(rule, meters={"input_tokens": 1000}, ts="2026-12-16T02:00:00Z", base=base_price())
        self.assertEqual(peak["total_micros"], 300)  # 10:00 上海，非峰谷
        offpeak = eval_rule(rule, meters={"input_tokens": 1000}, ts="2026-12-16T15:00:00Z", base=base_price())
        self.assertEqual(offpeak["total_micros"], 150)  # 23:00 上海，非峰时 1/2
        # 节假日当天同样的夜间窗口不命中
        rule_holiday = {
            "include_base_price": True,
            "modifiers": [{
                "id": "deepseek_offpeak", "effect": "multiply", "params": {"numerator": 1, "denominator": 2},
                "when": {"time_window": {"timezone": "Asia/Shanghai", "start": "22:00", "end": "06:00", "holidays": ["2026-12-16"]}},
            }],
        }
        self.assertEqual(eval_rule(rule_holiday, meters={"input_tokens": 1000}, ts="2026-12-16T15:00:00Z", base=base_price())["total_micros"], 300)

    def test_openai_long_context_override(self):
        base = base_price(input_price_micros=300000, output_price_micros=1200000)
        rule = {
            "include_base_price": True,
            "modifiers": [{
                "id": "openai_272k", "effect": "override_component", "target_meter": "input_tokens",
                "params": {"primitive": "unit", "params": {"unit_size": 1000000, "price_micros": 600000}},
                "when": {"field": "meters.input_tokens", "op": "gte", "value": 272000},
            }],
        }
        short = eval_rule(rule, meters={"input_tokens": 100000, "output_tokens": 10}, base=base)
        self.assertEqual(short["total_micros"], 30000 + 12)
        long = eval_rule(rule, meters={"input_tokens": 300000, "output_tokens": 10}, base=base)
        self.assertEqual(long["total_micros"], 180000 + 12)

    def test_anthropic_cache_ttl_matrix_and_batch(self):
        rule = {
            "components": [
                component("input_tokens", "unit", {"unit_size": 1000000, "price_micros": 300000}, id="input"),
                component("output_tokens", "unit", {"unit_size": 1000000, "price_micros": 1500000}, id="output"),
                component("cache_write_tokens", "dimensional_matrix", {
                    "dimensions": ["context.cache_ttl"],
                    "rows": [
                        {"match": {"context.cache_ttl": "5m"}, "unit_size": 1000000, "price_micros": 375000},
                        {"match": {"context.cache_ttl": "1h"}, "unit_size": 1000000, "price_micros": 600000},
                    ],
                }, id="cache_write"),
            ],
            "modifiers": [{
                "id": "anthropic_batch", "effect": "multiply", "params": {"factor": "0.5"},
                "when": {"field": "context.batch", "op": "eq", "value": True},
            }],
        }
        normal = eval_rule(rule, meters={"input_tokens": 1000, "output_tokens": 1000, "cache_write_tokens": 10000},
                           context={"cache_ttl": "1h", "batch": False})
        self.assertEqual({line["meter"]: line["amount_micros"] for line in normal["lines"]}[ "cache_write_tokens"], 6000)
        self.assertEqual(normal["total_micros"], 300 + 1500 + 6000)
        batch = eval_rule(rule, meters={"input_tokens": 1000, "output_tokens": 1000, "cache_write_tokens": 10000},
                          context={"cache_ttl": "1h", "batch": True})
        self.assertEqual(batch["total_micros"], (300 + 1500 + 6000) // 2)

    def test_openrouter_platform_fee_and_byok_free_threshold(self):
        rule = {
            "components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1_000_000}, id="base")],
            "modifiers": [{
                "id": "platform_fee", "effect": "percent_of",
                "params": {"percent": "5.5", "free_threshold_micros": 0, "min_micros": 1, "meter": "platform_fee"},
            }],
        }
        result = eval_rule(rule, meters={"input_tokens": 1})
        # 1,000,000 micros 的 5.5% = 55,000
        self.assertEqual(result["total_micros"], 1_055_000)
        byok = eval_rule({
            "components": [component("input_tokens", "unit", {"unit_size": 1, "price_micros": 1_000_000}, id="base")],
            "modifiers": [{
                "id": "byok_fee", "effect": "percent_of",
                "params": {"percent": "5", "free_threshold_micros": 500000, "meter": "byok_fee"},
            }],
        }, meters={"input_tokens": 1})
        fee = [line for line in byok["lines"] if line["meter"] == "byok_fee"][0]
        self.assertEqual(fee["amount_micros"], 25_000)
        self.assertEqual(byok["total_micros"], 1_025_000)

    def test_kimi_package_and_credit_equivalent(self):
        rule = {
            "components": [component("requests", "package", {"package_size": 1000, "price_micros": 5000}, id="requests_pack")],
            "credits": [{"id": "kimi_points", "primitive": "price_equivalent", "params": {"micros_per_credit": 1000}}],
        }
        result = eval_rule(rule, meters={"requests": 1001})
        self.assertEqual(result["total_micros"], 10000)
        self.assertEqual(result["total_credits"], 10)

    def test_glm_graduated_and_cel_credit(self):
        rule = {
            "components": [component("input_tokens", "tiered_graduated", {"tiers": [
                {"up_to": 32000, "unit_size": 1000, "price_micros": 1000},
                {"up_to": None, "unit_size": 1000, "price_micros": 2000},
            ]}, id="glm_input")],
            "credits": [{"id": "glm_factor", "primitive": "cel_expression",
                         "params": {"expression": "total_micros * context.credit_factor / 100"}}],
        }
        result = eval_rule(rule, meters={"input_tokens": 40000}, context={"credit_factor": 50})
        # 32*1000 + 8*2000 = 48000 micros；积分 = 48000 * 50 / 100 = 24000
        self.assertEqual(result["total_micros"], 48000)
        self.assertEqual(result["total_credits"], 24000)

    def test_minimax_matrix_and_video_allowance(self):
        rule = {
            "components": [
                component("input_tokens", "dimensional_matrix", {
                    "dimensions": ["context.service_tier"],
                    "rows": [
                        {"match": {"context.service_tier": "standard"}, "unit_size": 1000, "price_micros": 1000},
                        {"match": {"context.service_tier": "priority"}, "unit_size": 1000, "price_micros": 3000},
                    ],
                }, id="minimax_input"),
                component("videos", "allowance", {"free_quantity": 2, "unit_size": 1, "price_micros": 500}, id="minimax_video"),
            ],
        }
        result = eval_rule(rule, meters={"input_tokens": 2000, "videos": 4}, context={"service_tier": "priority"})
        amounts = {line["meter"]: line["amount_micros"] for line in result["lines"]}
        self.assertEqual(amounts["input_tokens"], 6000)
        self.assertEqual(amounts["videos"], 1000)
        self.assertEqual(result["total_micros"], 7000)


class PluginTests(unittest.TestCase):
    def test_custom_pricing_model_type_registration(self):
        name = "unit_test_flat_model"
        engine.PRICING_MODEL_TYPES.pop(name, None)

        def validate(rule_json, path):
            obj = engine._require_dict(rule_json, path, {"amount_micros", "meter"})
            engine._as_int(obj.get("amount_micros"), f"{path}.amount_micros", min_value=0)
            engine._valid_meter_name(obj.get("meter"), f"{path}.meter")

        def evaluate(rule_json, ctx):
            amount = Fraction(rule_json["amount_micros"], 1)
            meter = rule_json["meter"]
            return engine.RuleOutcome(
                lines=[engine.LineDraft(
                    meter=meter, primitive="flat", quantity=1, amount=amount,
                    price_tag="plugin:flat", trace=[{"step": "plugin"}],
                )],
                credits=[],
                trace=[{"step": "plugin", "amount": rule_json["amount_micros"]}],
                price_tags=["plugin:flat"],
                unpriced_reasons=[],
            )

        engine.register_pricing_model_type(engine.PricingModelTypeDefinition(
            name=name, description="test plugin", validate=validate, evaluate=evaluate,
        ))
        try:
            result = eval_rule({"amount_micros": 321, "meter": "flat_fee"}, model_type=name, meters={})
            self.assertEqual(result["status"], "priced")
            self.assertEqual(result["total_micros"], 321)
            self.assertEqual(result["price_tags"], ["plugin:flat"])
            with self.assertRaises(engine.PricingConfigError):
                eval_rule({"amount_micros": -1, "meter": "flat_fee"}, model_type=name, meters={})
        finally:
            engine.PRICING_MODEL_TYPES.pop(name, None)


if __name__ == "__main__":
    unittest.main()
