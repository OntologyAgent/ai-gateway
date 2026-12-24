"""M5.15–M5.18 订阅管理与订阅成本分摊测试：模板、纯函数、服务端到端与权限路由。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import main
from server.chat import routes as chat
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.pricing import service as pricing
from server.subscriptions import access as subscription_access
from server.subscriptions import cost as subscription_cost
from server.subscriptions import service as subscription_service
from server.subscriptions import templates as subscription_templates
from server.auth.store import AuthStore
from server.auth.permissions import (
    action_for_op,
    classify_route,
)


def _make_registry(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INT, type TEXT);"
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT, upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INT, enabled INT);"
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
    )
    conn.execute("INSERT INTO providers VALUES ('zhipu-coding','智谱 Coding Plan','ZHIPU_CODING_API_KEY',1,'zhipu-coding')")
    conn.execute("INSERT INTO endpoints VALUES ('e-54','zhipu-coding','glm-5.4','openai_chat','glm-5.4','https://open.bigmodel.cn/api/coding/paas/v4','chat',100,1)")
    conn.execute("INSERT INTO endpoints VALUES ('e-flash','zhipu-coding','glm-5.3-flash','openai_chat','glm-5.3-flash','https://open.bigmodel.cn/api/coding/paas/v4','chat',99,1)")
    conn.commit()
    conn.close()


def _make_usage(path: str, rows: list[tuple]) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE usage_events (request_id TEXT PRIMARY KEY, ts TEXT, tenant_id TEXT, virtual_key_id TEXT,"
        " subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, project_source TEXT,"
        " application_id TEXT, application_source TEXT, tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT,"
        " endpoint_id TEXT, status_code INT, tokens_in INT, tokens_out INT, cached_tokens INT, usage_state TEXT,"
        " latency_ms INT, ttft_ms INT);"
    )
    conn.executemany(
        "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


def _event(rid: str, ts: str, key: str, org: str, project: str, model: str, endpoint: str, tin: int, tout: int, state: str = "captured") -> tuple:
    return (
        rid, ts, "t1", key, "person", "u1", org, "internal", project, "key", "", "", "", "",
        "open.bigmodel.cn", model, endpoint, 200, tin, tout, 0, state, 100, None,
    )


class TemplateAndPureFunctionTests(unittest.TestCase):
    def test_template_catalog_multi_provider_and_terms(self):
        catalog = subscription_templates.load_template_catalog()
        self.assertEqual(len(catalog["entries"]), 11)
        zhipu = subscription_templates.match_templates(catalog, preset_id="zhipu-coding", model="glm-5.4")
        self.assertEqual([entry["plan_id"] for entry in zhipu], ["glm-coding-lite", "glm-coding-pro", "glm-coding-max"])
        for entry in zhipu:
            self.assertEqual(entry["provider_name"], "智谱 Coding Plan")
            self.assertEqual(entry["currency"], "CNY")
            self.assertEqual([item["term"] for item in entry["terms"]], ["month", "quarter", "year"])
            self.assertEqual(entry["terms"][0]["price_micros"], entry["price_json"]["price_micros"])
            self.assertEqual(entry["terms"][1]["price_micros"], entry["price_json"]["term_prices"]["quarter"])
            self.assertEqual(entry["terms"][2]["price_micros"], entry["price_json"]["term_prices"]["year"])
        kimi = subscription_templates.match_templates(catalog, preset_id="kimi-coding", model="kimi-k3.1-pro")
        self.assertEqual([entry["tier"] for entry in kimi], ["Plus", "Pro", "Max", "Ultra"])
        self.assertEqual([item["term"] for item in kimi[0]["terms"]], ["month", "year"])
        self.assertEqual(kimi[0]["terms"][0]["price_micros"], 99000000)
        minimax = subscription_templates.match_templates(catalog, preset_id="minimax-coding", model="MiniMax-M4")
        self.assertEqual([entry["tier"] for entry in minimax], ["Go", "Explore", "Build", "Scale"])
        self.assertEqual([item["term"] for item in minimax[0]["terms"]], ["month", "year"])
        self.assertEqual(minimax[0]["currency"], "USD")
        self.assertEqual(minimax[0]["terms"][0]["price_micros"], 22000000)
        self.assertEqual(subscription_templates.match_templates(catalog, preset_id="zhipu", model="glm-5.4"), [])
        self.assertEqual(subscription_templates.match_templates(catalog, preset_id="zhipu-coding", model="other"), [])

    def test_proration_mid_month_and_quarter_plan(self):
        holding = {"id": "h1", "status": "active", "starts_at": "2026-12-16T00:00:00Z", "ends_at": None,
                   "paid_amount_micros": 31000000, "currency": "CNY", "provider_id": "zhipu-coding"}
        # 12 月共 31 天，12-16 起覆盖 16 天（UTC 口径）
        amount = subscription_cost.prorate_holding_amount(holding, "2026-12", 0)
        self.assertIsNotNone(amount)
        self.assertEqual(amount["amount_micros"], 16000000)
        self.assertIsNone(subscription_cost.prorate_holding_amount(holding, "2026-11", 0))
        invalid = {**holding, "status": "invalid"}
        self.assertIsNone(subscription_cost.prorate_holding_amount(invalid, "2026-12", 0))
        self.assertFalse(subscription_cost.holding_active_at(invalid, "2026-12-20T00:00:00Z"))

    def test_proration_fixed_end_conserves_total(self):
        holding = {
            "id": "h-fixed", "status": "active",
            "starts_at": "2026-12-27T00:00:00Z", "ends_at": "2027-01-06T00:00:00Z",
            "paid_amount_micros": 1,
        }
        dec = subscription_cost.prorate_holding_amount(holding, "2026-12")
        jan = subscription_cost.prorate_holding_amount(holding, "2027-01")
        self.assertIsNotNone(dec)
        self.assertIsNotNone(jan)
        self.assertEqual(dec["amount_micros"] + jan["amount_micros"], 1)
        self.assertIsNone(subscription_cost.prorate_holding_amount(holding, "2026-11"))
        # 跨三个账期的奇数金额：合计严格等于实付
        holding3 = {
            "id": "h-fixed3", "status": "active",
            "starts_at": "2026-11-15T00:00:00Z", "ends_at": "2027-02-10T00:00:00Z",
            "paid_amount_micros": 1000007,
        }
        shares = [
            subscription_cost.prorate_holding_amount(holding3, period)["amount_micros"]
            for period in ("2026-11", "2026-12", "2027-01", "2027-02")
        ]
        self.assertEqual(sum(shares), 1000007)
        self.assertEqual(subscription_cost.prorate_holding_periods(holding3), dict(zip(("2026-11", "2026-12", "2027-01", "2027-02"), shares)))

    def test_cost_allocation_filter_is_scoped_to_bound_org(self):
        from server.pricing import routes as pricing_routes

        result = {
            "period": "2026-12",
            "status": "open",
            "summary": {"rule_version": "v1", "currency_totals": [{"currency": "CNY", "allocated_micros": 150, "unallocated_micros": 0, "tokens_total": 15, "event_count": 2}], "unrated": []},
            "lines": [
                {"org_id": "org1", "project_id": "p1", "currency": "CNY", "amount_micros": 100, "tokens_total": 10, "event_count": 1, "unallocated": 0, "holding_id": "h1"},
                {"org_id": "org2", "project_id": "p2", "currency": "CNY", "amount_micros": 50, "tokens_total": 5, "event_count": 1, "unallocated": 0, "holding_id": "h2"},
            ],
            "all_lines": None,
        }
        scope = {"unrestricted": False, "invalid": False, "org_ids": ["org1"], "projects": None}
        filtered, holdings = pricing_routes.filter_allocation_result(scope, result)
        self.assertEqual([line["org_id"] for line in filtered["lines"]], ["org1"])
        self.assertEqual(holdings, {"h1"})
        totals = filtered["summary"]["currency_totals"]
        self.assertEqual((totals[0]["allocated_micros"], totals[0]["tokens_total"]), (100, 10))
        self.assertEqual(totals[0]["reference_unit_price_micros"], 10000000)
        empty, no_holdings = pricing_routes.filter_allocation_result({"unrestricted": False, "invalid": True}, result)
        self.assertEqual(empty["lines"], [])
        self.assertEqual(no_holdings, set())
        same, unrestricted = pricing_routes.filter_allocation_result(None, result)
        self.assertIs(same, result)
        self.assertIsNone(unrestricted)
        # 项目受限的 org_member 只能看到本团队项目
        scoped_project = {"unrestricted": False, "invalid": False, "org_ids": ["org1"], "projects": ["other"]}
        filtered_p, holdings_p = pricing_routes.filter_allocation_result(scoped_project, result)
        self.assertEqual(filtered_p["lines"], [])
        self.assertEqual(holdings_p, set())

    def test_allocate_amount_conserves_total(self):
        shares = subscription_cost.allocate_amount(100, [("a", 1), ("b", 1), ("c", 1)])
        self.assertEqual(sum(shares.values()), 100)
        self.assertEqual(sorted(shares.values()), [33, 33, 34])
        self.assertEqual(subscription_cost.allocate_amount(0, [("a", 5)]), {"a": 0})
        self.assertEqual(subscription_cost.allocate_amount(10, [("a", 0)]), {})

    def test_reference_unit_price_rounding(self):
        self.assertEqual(subscription_cost.reference_unit_price(94400000, 4850), 19463917526)
        self.assertIsNone(subscription_cost.reference_unit_price(100, 0))
        self.assertEqual(subscription_cost.reference_unit_price(0, 10), 0)

    def test_weight_credit_fallback_and_unrated(self):
        plan = {"credit_charge_json": {"mode": "coefficient", "coefficient": "1"}, "rate_limits_json": {"allowed_models": ["glm-5.4"]}}
        rated = subscription_cost.compute_weight(plan, tokens_in=100, tokens_out=20, cached_tokens=0, model="glm-5.4", usage_state="captured")
        self.assertEqual((rated["status"], rated["basis"], rated["credits"], rated["weight"]), ("rated", "credits", 120, 120))
        fallback_plan = {"credit_charge_json": {"mode": "api_price"}, "rate_limits_json": {}}
        fallback = subscription_cost.compute_weight(fallback_plan, tokens_in=30, tokens_out=10, cached_tokens=0, model="glm-5.4", usage_state="captured")
        self.assertEqual((fallback["status"], fallback["basis"], fallback["weight"]), ("rated", "tokens", 40))
        not_allowed = subscription_cost.compute_weight(plan, tokens_in=1, tokens_out=1, cached_tokens=0, model="other", usage_state="captured")
        self.assertEqual((not_allowed["status"], not_allowed["reason"]), ("unrated", "model_not_covered"))
        missing = subscription_cost.compute_weight(plan, tokens_in=None, tokens_out=None, cached_tokens=None, model="glm-5.4", usage_state="not_captured")
        self.assertEqual((missing["status"], missing["reason"]), ("unrated", "missing_tokens"))


class SubscriptionServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.admin = str(self.dir / "admin.db")
        self.registry = str(self.dir / "reg.db")
        self.usage = str(self.dir / "usage.db")
        AuthStore(self.admin).initialize()
        _make_registry(self.registry)
        _make_usage(self.usage, [
            _event("r1", "2026-12-10T03:00:00Z", "vk1", "org1", "proj1", "glm-5.4", "e-54", 1000, 200),
            _event("r2", "2026-12-10T04:00:00Z", "vk2", "org2", "proj2", "glm-5.4", "e-54", 3000, 500),
            _event("r3", "2026-12-10T05:00:00Z", "vk1", "org1", "proj1", "glm-5.3-flash", "e-flash", 100, 50),
            _event("r4", "2026-12-10T06:00:00Z", "vk3", "org3", "proj3", "glm-5.4", "e-54", 300, 30, "not_captured"),
        ])
        self.catalog = subscription_templates.load_template_catalog()
        self.template = subscription_templates.match_templates(self.catalog, preset_id="zhipu-coding", model="glm-5.4")[0]
        self._create_plan_and_holding()

    def tearDown(self):
        self.tmp.cleanup()

    def _apply_ops(self, ops: list[dict], change_id: str):
        if ops and ops[0]["op"].startswith(("subscription_binding.", "subscription_cost.")):
            code, report, _ = subscription_service.plan_change(ops, change_id, self.admin, self.registry)
            self.assertEqual(code, 0, report)
            doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": ops}
            code, report, _ = subscription_service.apply_change(doc, self.admin, self.registry, self.usage)
            self.assertEqual(code, 0, report)
            return report
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": ops}
        code, report, _ = pricing.plan_price_change(ops, change_id, self.admin, self.registry)
        self.assertEqual(code, 0, report)
        code, report, _ = pricing.apply_price_change(doc, self.admin, self.registry)
        self.assertEqual(code, 0, report)
        return report

    def _create_plan_and_holding(self):
        tpl = self.template
        plan_op = {
            "op": "billing_plan.publish", "id": tpl["plan_id"], "provider_id": "zhipu-coding",
            "product_line": tpl["product_line"], "name": tpl["name"], "tier": tpl["tier"],
            "currency": tpl["currency"], "effective_from": "2026-12-01T00:00:00Z",
            "price_json": tpl["price_json"], "quotas_json": tpl["quotas_json"],
            "credit_charge_json": tpl["credit_charge_json"], "rate_limits_json": tpl["rate_limits_json"],
            "overage_json": tpl["overage_json"], "eligibility_json": tpl["eligibility_json"], "note": tpl["note"],
        }
        self._apply_ops([plan_op], "c-plan")
        holding_op = {
            "op": "billing_plan_holding.upsert", "id": "sub-glm-lite", "provider_id": "zhipu-coding",
            "plan_id": tpl["plan_id"], "plan_version": 1, "provider_account_ref": "acct-1",
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": None,
            "paid_amount_micros": tpl["price_json"]["price_micros"], "auto_renew": True,
            "status": "active", "note": "",
        }
        self._apply_ops([holding_op], "c-hold")

    def test_subscription_binding_and_multi_key_shared_pool(self):
        self._apply_ops([
            {"op": "subscription_binding.upsert", "holding_id": "sub-glm-lite", "scope_kind": "provider_id", "scope_value": "zhipu-coding"}
        ], "c-bind")
        subs = subscription_service.list_subscriptions(self.admin, self.registry, preset_id="zhipu-coding")
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["allowed_models"], ["glm-5.4", "glm-5.3-flash"])
        self.assertEqual(len(subs[0]["bindings"]), 1)
        # 同一接入方多个 key / endpoint 全部进同一订阅分母：r1+r2+r3 rated，r4 未评级
        alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "org")
        self.assertEqual(alloc["status"], "open")
        lines = alloc["lines"]
        self.assertEqual(sum(line["amount_micros"] for line in lines), 94400000)
        org_amounts = {line["org"]: line["amount_micros"] for line in lines}
        self.assertEqual(org_amounts["org1"] + org_amounts["org2"], 94400000)
        self.assertNotIn("org3", org_amounts, "未评级请求不进分摊分母")
        total = alloc["summary"]["currency_totals"][0]
        self.assertEqual(total["allocated_micros"], 94400000)
        self.assertEqual(total["unallocated_micros"], 0)
        self.assertEqual(total["tokens_total"], 4850)
        self.assertEqual(total["reference_unit_price_micros"], subscription_cost.reference_unit_price(94400000, 4850))
        self.assertEqual(alloc["summary"]["unrated"][0]["reason"], "missing_tokens")

    def test_unbound_usage_is_unrated_and_bill_unallocated(self):
        # 新增第二个同接入方订阅且都不绑定 → 归属不唯一，全部用量未评级，账单整笔进未分摊
        holding_op = {
            "op": "billing_plan_holding.upsert", "id": "sub-glm-max", "provider_id": "zhipu-coding",
            "plan_id": self.template["plan_id"], "plan_version": 1, "provider_account_ref": "acct-2",
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": None, "paid_amount_micros": 94400000,
            "auto_renew": True, "status": "active", "note": "",
        }
        self._apply_ops([holding_op], "c-hold2")
        alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "org")
        unallocated = [line for line in alloc["lines"] if line["unallocated"] == 1]
        self.assertTrue(unallocated)
        self.assertTrue(all(line["unallocated_reason"] in ("all_unrated", "no_usage_weight") for line in unallocated))
        self.assertEqual(alloc["summary"]["unrated"][0]["reason"], "ambiguous_subscription")
        self.assertEqual(
            sum(line["amount_micros"] for line in unallocated),
            alloc["summary"]["currency_totals"][0]["unallocated_micros"],
        )

    def test_record_bill_and_draft_allocation(self):
        self._apply_ops([
            {"op": "subscription_binding.upsert", "holding_id": "sub-glm-lite", "scope_kind": "provider_id", "scope_value": "zhipu-coding"}
        ], "c-bind")
        self._apply_ops([
            {"op": "subscription_cost.record", "period": "2026-12", "holding_id": "sub-glm-lite",
             "amount_micros": 100000000, "source": "manual", "invoice_ref": "INV-1", "note": "实际账单"}
        ], "c-bill")
        bills = subscription_service.list_bills(self.admin, self.registry, "2026-12")["bills"]
        self.assertEqual(len(bills), 1)
        self.assertEqual((bills[0]["amount_micros"], bills[0]["source"], bills[0]["confirmed"]), (100000000, "manual", True))
        # 草稿重算
        draft = subscription_service.run_allocation_draft(self.admin, self.usage, self.registry, "2026-12", "admin")
        self.assertEqual(sum(line["amount_micros"] for line in draft["lines"]), 100000000)
        # 重新录入账单后仍按最新手工账单分摊，无锁定阻塞
        self._apply_ops([
            {"op": "subscription_cost.record", "period": "2026-12", "holding_id": "sub-glm-lite",
             "amount_micros": 90000000, "source": "manual", "invoice_ref": "INV-2", "note": "更正账单"}
        ], "c-bill-2")
        alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "org")
        self.assertEqual(alloc["status"], "draft")
        self.assertEqual(sum(line["amount_micros"] for line in alloc["lines"]), 90000000)
        draft2 = subscription_service.run_allocation_draft(self.admin, self.usage, self.registry, "2026-12", "admin")
        self.assertEqual(sum(line["amount_micros"] for line in draft2["lines"]), 90000000)

    def test_record_bill_rejects_period_outside_service_window(self):
        code, report, _ = subscription_service.plan_change(
            [{"op": "subscription_cost.record", "period": "2026-06", "holding_id": "sub-glm-lite",
              "amount_micros": 100, "source": "manual"}],
            "c-bill-outside", self.admin, self.registry,
        )
        self.assertEqual(code, 2, report)
        self.assertTrue(any("不在订阅服务期内" in err for err in report["errors"]), report)

    def test_same_document_plan_publish_and_holding(self):
        tpl = next(
            item for item in subscription_templates.match_templates(self.catalog, preset_id="zhipu-coding", model="glm-5.4")
            if item["plan_id"] == "glm-coding-max"
        )
        term = next(item for item in tpl["terms"] if item["term"] == "year")
        plan_op = {
            "op": "billing_plan.publish", "id": tpl["plan_id"], "provider_id": tpl["preset_id"],
            "product_line": tpl["product_line"], "name": tpl["name"], "tier": tpl["tier"],
            "currency": tpl["currency"], "effective_from": "2026-12-16T16:00:00Z",
            "price_json": tpl["price_json"], "quotas_json": tpl["quotas_json"],
            "credit_charge_json": tpl["credit_charge_json"], "rate_limits_json": tpl["rate_limits_json"],
            "overage_json": tpl["overage_json"], "eligibility_json": tpl["eligibility_json"], "note": tpl["note"],
        }
        holding_op = {
            "op": "billing_plan_holding.upsert", "id": "sub-glm-max-year-same-doc",
            "provider_id": tpl["preset_id"], "plan_id": tpl["plan_id"], "plan_version": 1,
            "provider_account_ref": "", "starts_at": "2026-12-16T16:00:00Z",
            "ends_at": "2027-12-16T16:00:00Z", "paid_amount_micros": term["price_micros"],
            "auto_renew": True, "status": "active", "note": term["label"],
        }
        ops = [plan_op, holding_op]
        code, report, detail = pricing.plan_price_change(ops, "c-same-doc", self.admin, self.registry)
        self.assertEqual(code, 0, (detail, report))
        self.assertTrue(report["ok"], report.get("errors"))
        self.assertEqual([change["op"] for change in report["changes"]], ["billing_plan.publish", "billing_plan_holding.upsert"])
        self.assertEqual(report["changes"][1]["after"]["currency"], "CNY")
        doc = {"change_id": "c-same-doc", "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": ops}
        code, report, detail = pricing.apply_price_change(doc, self.admin, self.registry)
        self.assertEqual(code, 0, (detail, report))
        plans = pricing.list_billing_plans(self.admin, self.registry, id_filter="glm-coding-max")
        self.assertEqual([(row["id"], row["version"]) for row in plans], [("glm-coding-max", 1)])
        holdings = pricing.list_billing_plan_holdings(self.admin, self.registry, plan_id_filter="glm-coding-max")
        self.assertEqual([row["id"] for row in holdings], ["sub-glm-max-year-same-doc"])
        self.assertEqual(holdings[0]["paid_amount_micros"], term["price_micros"])
        # 引用不存在的版本仍拒绝
        bad = dict(holding_op, id="sub-bad-version", plan_version=9)
        code, report, _ = pricing.plan_price_change([bad], "c-bad-version", self.admin, self.registry)
        self.assertEqual(code, 2)
        self.assertTrue(any("套餐条目不存在" in err for err in report["errors"]))

    def test_binding_conflict_and_routes_permissions(self):
        # 同一 holder 的第二个订阅绑定同一个 provider 应冲突
        holding_op = {
            "op": "billing_plan_holding.upsert", "id": "sub-glm-max", "provider_id": "zhipu-coding",
            "plan_id": self.template["plan_id"], "plan_version": 1, "provider_account_ref": "acct-2",
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": None, "paid_amount_micros": 94400000,
            "auto_renew": True, "status": "active", "note": "",
        }
        self._apply_ops([holding_op], "c-hold2")
        self._apply_ops([
            {"op": "subscription_binding.upsert", "holding_id": "sub-glm-lite", "scope_kind": "provider_id", "scope_value": "zhipu-coding"}
        ], "c-bind1")
        code, report, _ = subscription_service.plan_change([
            {"op": "subscription_binding.upsert", "holding_id": "sub-glm-max", "scope_kind": "provider_id", "scope_value": "zhipu-coding"}
        ], "c-bind2", self.admin, self.registry)
        self.assertEqual(code, 2)
        self.assertTrue(any("已绑定到其它订阅" in err for err in report["errors"]))
        self.assertEqual(action_for_op("subscription_binding.upsert"), "config.write")
        self.assertEqual(action_for_op("subscription_cost.record"), "price.write")
        self.assertEqual(classify_route("GET", "/api/subscriptions"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/pricing/subscription-templates"), ("action", "config.read"))
        self.assertEqual(classify_route("GET", "/api/costs/allocation"), ("action", "usage.summary.read"))
        self.assertEqual(classify_route("POST", "/api/costs/allocation/run"), ("action", "price.write"))



class SubscriptionChatToolTests(unittest.TestCase):
    """M5.15–M5.18 对话读写工具：读工具、写表单预填/校验、权限映射与 A2UI 表格。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.admin = str(self.dir / "admin.db")
        self.registry = str(self.dir / "reg.db")
        self.usage = str(self.dir / "usage.db")
        AuthStore(self.admin).initialize()
        _make_registry(self.registry)
        _make_usage(self.usage, [
            _event("r1", "2026-12-10T03:00:00Z", "vk1", "org1", "proj1", "glm-5.4", "e-54", 1000, 200),
            _event("r2", "2026-12-10T04:00:00Z", "vk2", "org2", "proj2", "glm-5.4", "e-54", 3000, 500),
        ])
        catalog = subscription_templates.load_template_catalog()
        tpl = subscription_templates.match_templates(catalog, preset_id="zhipu-coding", model="glm-5.4")[0]
        plan_op = {
            "op": "billing_plan.publish", "id": tpl["plan_id"], "provider_id": "zhipu-coding",
            "product_line": tpl["product_line"], "name": tpl["name"], "tier": tpl["tier"],
            "currency": tpl["currency"], "effective_from": "2026-12-01T00:00:00Z",
            "price_json": tpl["price_json"], "quotas_json": tpl["quotas_json"],
            "credit_charge_json": tpl["credit_charge_json"], "rate_limits_json": tpl["rate_limits_json"],
            "overage_json": tpl["overage_json"], "eligibility_json": tpl["eligibility_json"], "note": tpl["note"],
        }
        holding_op = {
            "op": "billing_plan_holding.upsert", "id": "sub-glm-lite", "provider_id": "zhipu-coding",
            "plan_id": tpl["plan_id"], "plan_version": 1, "provider_account_ref": "acct-1",
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": None,
            "paid_amount_micros": tpl["price_json"]["price_micros"], "auto_renew": True,
            "status": "active", "note": "",
        }
        doc = {"change_id": "c-seed", "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": [plan_op]}
        code, report, _ = pricing.plan_price_change([plan_op], "c-seed", self.admin, self.registry)
        self.assertEqual(code, 0, report)
        code, report, _ = pricing.apply_price_change(doc, self.admin, self.registry)
        self.assertEqual(code, 0, report)
        code, report, _ = pricing.plan_price_change([holding_op], "c-seed-hold", self.admin, self.registry)
        self.assertEqual(code, 0, report)
        doc2 = {"change_id": "c-seed-hold", "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": [holding_op]}
        code, report, _ = pricing.apply_price_change(doc2, self.admin, self.registry)
        self.assertEqual(code, 0, report)
        code, report, _ = subscription_service.plan_change(
            [{"op": "subscription_binding.upsert", "holding_id": "sub-glm-lite", "scope_kind": "provider_id", "scope_value": "zhipu-coding"}],
            "c-seed-bind", self.admin, self.registry,
        )
        self.assertEqual(code, 0, report)
        code, report, _ = subscription_service.apply_change(
            {"change_id": "c-seed-bind", "actor": "admin", "source_ip": "127.0.0.1", "reason": "test",
             "ops": [{"op": "subscription_binding.upsert", "holding_id": "sub-glm-lite", "scope_kind": "provider_id", "scope_value": "zhipu-coding"}]},
            self.admin, self.registry, self.usage,
        )
        self.assertEqual(code, 0, report)

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_tools_a2ui_and_permissions(self):
        names = {item["name"] for item in chat_tools.DECLARATIONS}
        for name in ("list_subscription_templates", "list_subscriptions", "list_subscription_costs"):
            self.assertIn(name, names)
            for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
                self.assertTrue(chat._tool_allowed(role, name, {}), (role, name))
        for role in ("platform_admin", "cost_admin"):
            for kind in ("subscription_create", "subscription_cost_record"):
                self.assertTrue(chat._tool_allowed(role, "propose_" + kind, {}), (role, kind))
        for role in ("ops", "internal_readonly"):
            for kind in ("subscription_create", "subscription_cost_record"):
                self.assertFalse(chat._tool_allowed(role, "propose_" + kind, {}), (role, kind))
        for role in ("platform_admin", "ops"):
            for kind in ("subscription_binding_upsert", "subscription_binding_remove"):
                self.assertTrue(chat._tool_allowed(role, "propose_" + kind, {}), (role, kind))
        for role in ("cost_admin", "internal_readonly"):
            for kind in ("subscription_binding_upsert", "subscription_binding_remove"):
                self.assertFalse(chat._tool_allowed(role, "propose_" + kind, {}), (role, kind))
        self.assertEqual(action_for_op("subscription_binding.upsert"), "config.write")
        self.assertIsNone(action_for_op("cost_adjustment.create"))

        templates = chat_tools.dispatch("list_subscription_templates", {})
        self.assertTrue(templates["ok"], templates)
        self.assertEqual(templates["total"], 11)
        self.assertEqual(chat_tools.dispatch("list_subscription_templates", {"preset_id": "kimi-coding"})["total"], 4)
        self.assertEqual(chat_tools.dispatch("list_subscription_templates", {"model": "glm-5.4"})["total"], 3)
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_subscription_templates", templates, "tpl")
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertEqual(len(blocks[0]["rows"]), 11)
        self.assertIn("连续包季", "".join(blocks[0]["rows"][0]))

        with mock.patch.object(main, "ADMIN_DB", self.admin), mock.patch.object(main, "REGISTRY_DB", self.registry), mock.patch.object(main, "USAGE_DB", self.usage):
            subs = chat_tools.dispatch("list_subscriptions", {})
            self.assertTrue(subs["ok"], subs)
            self.assertEqual(subs["total"], 1)
            self.assertEqual(subs["subscriptions"][0]["id"], "sub-glm-lite")
            self.assertEqual(subs["subscriptions"][0]["bindings"][0]["scope_value"], "zhipu-coding")
            one = chat_tools.dispatch("list_subscriptions", {"id": "sub-glm-lite"})
            self.assertTrue(one["ok"], one)
            self.assertEqual(one["subscription"]["id"], "sub-glm-lite")
            self.assertFalse(chat_tools.dispatch("list_subscriptions", {"id": "no-such"})["ok"])
            blocks, diagnostics = chat_a2ui.blocks_for_tool("list_subscriptions", subs, "sub")
            self.assertEqual(diagnostics, [])
            self.assertEqual(blocks[0]["rows"][0][0], "sub-glm-lite")

            costs = chat_tools.dispatch("list_subscription_costs", {"period": "2026-12", "group_by": "org"})
            self.assertTrue(costs["ok"], costs)
            self.assertEqual(costs["period"], "2026-12")
            self.assertEqual(costs["bills"]["period"], "2026-12")
            self.assertEqual(len(costs["allocation"]["lines"]), 2)
            self.assertIn("periods", costs)
            blocks, diagnostics = chat_a2ui.blocks_for_tool("list_subscription_costs", costs, "cost")
            self.assertEqual(diagnostics, [])
            titles = [block.get("title") for block in blocks]
            self.assertTrue(any("分摊汇总" in title for title in titles))
            self.assertTrue(any("分摊明细" in title for title in titles))
            self.assertTrue(any("订阅账单" in title for title in titles))
            periods = chat_tools.dispatch("list_subscription_costs", {"view": "periods"})
            self.assertTrue(periods["ok"])
            self.assertIn("periods", periods)
            alloc_only = chat_tools.dispatch("list_subscription_costs", {"period": "2026-12", "view": "allocation", "group_by": "org"})
            self.assertTrue(alloc_only["ok"], alloc_only)
            alloc_blocks, alloc_diag = chat_a2ui.blocks_for_tool("list_subscription_costs", alloc_only, "cost-alloc")
            self.assertEqual(alloc_diag, [])
            self.assertTrue(any("分摊明细" in str(block.get("title")) for block in alloc_blocks))
            bills_only = chat_tools.dispatch("list_subscription_costs", {"period": "2026-12", "view": "bills"})
            self.assertTrue(bills_only["ok"], bills_only)
            bill_blocks, bill_diag = chat_a2ui.blocks_for_tool("list_subscription_costs", bills_only, "cost-bills")
            self.assertEqual(bill_diag, [])
            self.assertTrue(any("订阅账单" in str(block.get("title")) for block in bill_blocks))
            self.assertFalse(chat_tools.dispatch("list_subscription_costs", {"period": "2026-13"})["ok"])
            self.assertFalse(chat_tools.dispatch("list_subscription_costs", {"view": "bogus"})["ok"])

    def test_write_forms_prefill_and_validation(self):
        # 新建订阅：模板匹配、周期、日期与编号校验
        proposed = chat_write.propose("subscription_create", {
            "preset_id": "kimi-coding", "term": "year", "date": "2026-12-17", "subscription_id": "sub-kimi-plus-chat",
        })
        self.assertTrue(proposed["ok"], proposed)
        values = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
        self.assertEqual(proposed["form"]["action"], "plan_subscription_create")
        self.assertEqual(values["template_id"], "kimi-code-plus")
        self.assertEqual(values["term"], "year")
        self.assertEqual(values["date"], "2026-12-17")
        self.assertEqual(values["subscription_id"], "sub-kimi-plus-chat")
        self.assertEqual(chat_write.validate_values("subscription_create", values), [])
        # 周期不在模板内与未给 template_id 时按模型匹配
        self.assertNotEqual(chat_write.validate_values("subscription_create", {**values, "template_id": "kimi-code-plus", "term": "quarter"}), [])
        kimi = chat_write.propose("subscription_create", {"template_id": "kimi-code-plus", "term": "quarter"})
        self.assertFalse(kimi["ok"])
        generated = chat_write.propose("subscription_create", {"template_id": "minimax-m-plan-go", "date": "2026-12-17"})
        self.assertTrue(generated["ok"], generated)
        gen_values = {field["name"]: field.get("value") for field in generated["form"]["fields"]}
        self.assertTrue(gen_values["subscription_id"].startswith("sub-minimax-m-plan-go-month-20261217"))
        self.assertEqual(generated["form"]["fields"][0]["value"], "minimax-m-plan-go")
        self.assertEqual(chat_write.validate_values("subscription_create", gen_values), [])
        self.assertNotEqual(chat_write.validate_values("subscription_create", {**gen_values, "date": "2026-13-40"}), [])
        self.assertNotEqual(chat_write.validate_values("subscription_create", {**gen_values, "subscription_id": "Bad ID!"}), [])

        with mock.patch.object(main, "ADMIN_DB", self.admin), mock.patch.object(main, "REGISTRY_DB", self.registry), mock.patch.object(main, "USAGE_DB", self.usage):
            # 绑定 / 解绑
            bind = chat_write.propose("subscription_binding_upsert", {
                "holding_id": "sub-glm-lite", "scope_kind": "endpoint_id", "scope_value": "e-54",
            })
            self.assertTrue(bind["ok"], bind)
            bv = {field["name"]: field.get("value") for field in bind["form"]["fields"]}
            self.assertEqual(bv["holding_id"], "sub-glm-lite")
            self.assertEqual(chat_write.validate_values("subscription_binding_upsert", bv), [])
            self.assertFalse(chat_write.propose("subscription_binding_upsert", {"holding_id": "no-such-sub"})["ok"])
            self.assertNotEqual(chat_write.validate_values("subscription_binding_upsert", {**bv, "scope_kind": "bogus"}), [])
            missing_binding = chat_write.propose("subscription_binding_remove", {
                "holding_id": "sub-glm-lite", "scope_kind": "endpoint_id", "scope_value": "e-54",
            })
            self.assertFalse(missing_binding["ok"])
            existing_binding = chat_write.propose("subscription_binding_remove", {
                "holding_id": "sub-glm-lite", "scope_kind": "provider_id", "scope_value": "zhipu-coding",
            })
            self.assertTrue(existing_binding["ok"], existing_binding)

            # 订阅账单：金额、账期、预填自动摊销
            bill = chat_write.propose("subscription_cost_record", {"period": "2026-12", "holding_id": "sub-glm-lite"})
            self.assertTrue(bill["ok"], bill)
            bill_values = {field["name"]: field.get("value") for field in bill["form"]["fields"]}
            self.assertEqual(bill["form"]["action"], "plan_subscription_cost_record")
            self.assertEqual(bill_values["period"], "2026-12")
            self.assertNotEqual(bill_values["amount"], "")
            self.assertEqual(chat_write.validate_values("subscription_cost_record", bill_values), [])
            self.assertNotEqual(chat_write.validate_values("subscription_cost_record", {**bill_values, "amount": "-1"}), [])
            self.assertNotEqual(chat_write.validate_values("subscription_cost_record", {**bill_values, "amount": "1.1234567"}), [])
            self.assertNotEqual(chat_write.validate_values("subscription_cost_record", {**bill_values, "period": "2026/12"}), [])
            self.assertFalse(chat_write.propose("subscription_cost_record", {"holding_id": "no-such-sub"})["ok"])

            # 禁用 / 非表：工具清单仍由声明生成
            self.assertIn("propose_subscription_create", chat.TOOLS)
            self.assertNotIn("propose_cost_period_lock", chat.TOOLS)
            self.assertNotIn("propose_cost_adjustment_create", chat.TOOLS)



def _gateway_presets_file() -> Path:
    root = os.environ.get("AGW_GATEWAY_ROOT")
    base = Path(root) if root else Path(__file__).resolve().parents[3]
    return base / "gateway" / "provider-presets.json"


def _load_gateway_presets_file() -> list[dict]:
    path = _gateway_presets_file()
    if not path.exists():
        raise AssertionError(
            "找不到网关 provider-presets.json：" + str(path) + "（可用 AGW_GATEWAY_ROOT 指向 AI-Gateway 仓库）"
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    presets = payload.get("presets") if isinstance(payload, dict) else None
    if not isinstance(presets, list):
        raise AssertionError("网关 provider-presets.json 形状不对")
    return presets


class SubscriptionAccessTests(unittest.IsolatedAsyncioTestCase):
    """订阅模板 → 接入配置与 API-Key 可用性验证（新建订阅时可选添加接入）。"""

    class _Resp:
        def __init__(self, status, payload=None, json_error=False):
            self.status_code = status
            self._payload = payload
            self._json_error = json_error

        def json(self):
            if self._json_error:
                raise ValueError("bad json")
            return self._payload

    def setUp(self):
        self.gateway_presets = _load_gateway_presets_file()

    def test_subscription_templates_match_gateway_provider_presets(self):
        catalog = subscription_templates.load_template_catalog()
        by_preset = {item["preset_id"]: item for item in self.gateway_presets if isinstance(item, dict)}
        template_presets = {entry["preset_id"] for entry in catalog["entries"]}
        self.assertFalse(hasattr(subscription_access, "ACCESS_PRESETS"), "接入预设不应在管理面保存副本")
        for preset_id in sorted(template_presets):
            self.assertIn(preset_id, by_preset, "订阅模板引用的 preset_id 必须在网关 provider-presets.json 中存在")
            preset = by_preset[preset_id]
            self.assertTrue(str(preset.get("models_url") or "").startswith("https://"), preset_id)
            self.assertIn(preset.get("models_auth"), ("bearer", "anthropic", "none"), preset_id)
            self.assertTrue(preset.get("protocols"), preset_id)
            for protocol in preset["protocols"]:
                self.assertTrue(str(preset["base_urls"].get(protocol) or "").startswith("https://"), (preset_id, protocol))
            gateway_models = set()
            for model in preset.get("default_models") or []:
                if isinstance(model, dict):
                    gateway_models.add(str(model.get("client") or ""))
                    gateway_models.add(str(model.get("upstream") or ""))
            template_models = {
                model for entry in catalog["entries"] if entry["preset_id"] == preset_id for model in entry["models"]
            }
            self.assertTrue(template_models.issubset(gateway_models), (preset_id, sorted(template_models - gateway_models)))
            access = subscription_access.access_for_preset(preset_id, self.gateway_presets)
            self.assertIsNotNone(access)
            self.assertEqual(access["preset_id"], preset_id)
            self.assertEqual(access["provider_name"], preset["name"])
            self.assertEqual(access["protocols"], preset["protocols"])
            self.assertEqual(access["base_urls"], preset["base_urls"])
            self.assertEqual(access["models_url"], preset["models_url"])
            self.assertEqual(access["models_auth"], preset["models_auth"])
            self.assertEqual(access["icon_key"], preset["icon_key"])
            self.assertEqual(access["brand_color"], preset["brand_color"])
            self.assertEqual(access["website"], preset["website"])
            self.assertEqual(access["api_key_url"], preset["api_key_url"])
            self.assertEqual(access["default_models"], preset["default_models"])
        minimax = subscription_access.access_for_preset("minimax", self.gateway_presets)
        self.assertEqual(minimax["base_urls"]["openai_chat"], "https://api.minimax.io/v1")
        self.assertEqual(minimax["base_urls"]["anthropic_messages"], "https://api.minimax.io/anthropic")
        self.assertEqual(minimax["models_url"], "https://api.minimax.io/v1/models")
        self.assertIsNone(subscription_access.access_for_preset("no-such-preset", self.gateway_presets))

    def test_access_for_preset_follows_gateway_loader_not_local_copy(self):
        mutated = json.loads(json.dumps(self.gateway_presets))
        target = next(item for item in mutated if item.get("preset_id") == "zhipu-coding")
        target["name"] = "测试网关预设名"
        target["base_urls"]["openai_chat"] = "https://gateway-source.example.test/v1"
        with mock.patch.object(subscription_access, "load_gateway_presets", return_value=mutated) as loader:
            access = subscription_access.access_for_preset("zhipu-coding")
        self.assertEqual(access["provider_name"], "测试网关预设名")
        self.assertEqual(access["base_urls"]["openai_chat"], "https://gateway-source.example.test/v1")
        self.assertEqual(loader.call_count, 1)

    def test_access_for_preset_gateway_loader_failure(self):
        with mock.patch.object(
            subscription_access, "load_gateway_presets", side_effect=RuntimeError("gateway_unreachable:ConnectError")
        ):
            with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
                subscription_access.access_for_preset("zhipu-coding")
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("gateway_presets_unavailable", 503))
        self.assertIn("gateway_unreachable:ConnectError", ctx.exception.detail)

    async def test_verify_key_rejects_missing_or_invalid_gateway_preset(self):
        without_minimax = [item for item in self.gateway_presets if item.get("preset_id") != "minimax-coding"]
        with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
            await subscription_access.verify_key("minimax-m-plan-go", "sk-test-secret-key-1234567890", presets=without_minimax)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("access_preset_missing", 422))

        broken = json.loads(json.dumps(self.gateway_presets))
        target = next(item for item in broken if item.get("preset_id") == "zhipu-coding")
        target["models_url"] = ""
        with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
            await subscription_access.verify_key("glm-coding-lite", "sk-test-secret-key-1234567890", presets=broken)
        self.assertEqual(ctx.exception.code, "models_url_missing")

        target = next(item for item in broken if item.get("preset_id") == "zhipu-coding")
        target["models_url"] = "https://open.bigmodel.cn/api/coding/paas/v4/models"
        target["base_urls"].pop("openai_chat", None)
        with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
            await subscription_access.verify_key("glm-coding-lite", "sk-test-secret-key-1234567890", presets=broken)
        self.assertEqual(ctx.exception.code, "access_preset_invalid")

    async def test_verify_key_success_filters_models_and_hides_key(self):
        key = "sk-test-secret-key-1234567890"
        upstream = mock.AsyncMock(
            return_value=self._Resp(200, {"data": [{"id": "MiniMax-M4"}, {"id": "MiniMax-M3.1-Flash"}, {"id": "other-model"}]})
        )
        with mock.patch.object(subscription_access, "_fetch_models", upstream):
            result = await subscription_access.verify_key("minimax-m-plan-go", "  " + key + "  ", presets=self.gateway_presets)
        self.assertTrue(result["ok"])
        self.assertEqual(result["template_id"], "minimax-m-plan-go")
        self.assertEqual(result["preset_id"], "minimax-coding")
        self.assertEqual(result["provider_name"], "MiniMax M Plan")
        self.assertEqual(result["model_count"], 3)
        self.assertEqual(result["matched_models"], ["MiniMax-M4", "MiniMax-M3.1-Flash"])
        self.assertEqual(result["access"]["preset_id"], "minimax-coding")
        self.assertEqual(result["access"]["provider_name"], "MiniMax M Plan")
        self.assertEqual(result["access"]["base_urls"]["openai_chat"], "https://api.minimax.io/v1")
        self.assertEqual(upstream.await_args.args[0]["base_urls"]["openai_chat"], "https://api.minimax.io/v1")
        self.assertNotIn(key, json.dumps(result, ensure_ascii=False))
        self.assertEqual(upstream.await_args.args[1], key, "传给上游的 Key 应去掉首尾空白")

    async def test_verify_key_maps_upstream_model_ids_to_client_names(self):
        key = "sk-test-secret-key-1234567890"
        upstream_payload = {
            "data": [
                {"id": "k3.1-pro"}, {"id": "k3.2-flash"}, {"id": "k3.1-pro-highspeed"},
                {"id": "k3"}, {"id": "k3-256k"}, {"id": "kimi-for-coding"},
                {"id": "kimi-for-coding-highspeed"}, {"id": "other-model"},
            ]
        }
        upstream = mock.AsyncMock(return_value=self._Resp(200, upstream_payload))
        with mock.patch.object(subscription_access, "_fetch_models", upstream):
            result = await subscription_access.verify_key("kimi-code-pro", key, presets=self.gateway_presets)
        self.assertEqual(result["matched_models"], [
            "kimi-k3.1-pro", "k3.2-flash", "kimi-k3.1-pro-highspeed", "k3",
            "k3-256k", "kimi-for-coding", "kimi-for-coding-highspeed",
        ])
        self.assertEqual(result["model_count"], 8)
        with mock.patch.object(subscription_access, "_fetch_models", upstream):
            plus = await subscription_access.verify_key("kimi-code-plus", key, presets=self.gateway_presets)
        self.assertEqual(plus["matched_models"], [
            "kimi-k3.1-pro", "k3.2-flash", "k3", "k3-256k", "kimi-for-coding",
        ], "Plus 档不应包含 Pro 档才有的 Highspeed 模型")

    async def test_verify_key_error_categories(self):
        key = "sk-good-shape-key-123456"
        cases = [
            (self._Resp(401, {"error": "bad key"}), "key_rejected", 422),
            (self._Resp(403, {"error": "forbidden"}), "key_rejected", 422),
            (self._Resp(500, None), "models_http_error", 502),
            (self._Resp(200, None, json_error=True), "models_invalid_json", 502),
        ]
        for response, code, status in cases:
            with self.subTest(code=code, status=response.status_code):
                with mock.patch.object(subscription_access, "_fetch_models", mock.AsyncMock(return_value=response)):
                    with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
                        await subscription_access.verify_key("glm-coding-lite", key, presets=self.gateway_presets)
                self.assertEqual((ctx.exception.code, ctx.exception.status), (code, status))
                self.assertNotIn(key, ctx.exception.detail)

        with mock.patch.object(
            subscription_access, "_fetch_models", mock.AsyncMock(side_effect=httpx.ConnectError("refused"))
        ):
            with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
                await subscription_access.verify_key("glm-coding-lite", key, presets=self.gateway_presets)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("models_unreachable", 502))

        with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
            await subscription_access.verify_key("no-such-template", key, presets=self.gateway_presets)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("subscription_template_not_found", 404))

        for bad_key in ("", "short", "sk-has space 12345", "sk-test\nkey-12345"):
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(subscription_access.SubscriptionAccessError) as ctx:
                    await subscription_access.verify_key("glm-coding-lite", bad_key, presets=self.gateway_presets)
                self.assertEqual(ctx.exception.status, 422)
                self.assertIn(ctx.exception.code, ("api_key_required", "invalid_api_key"))

    async def test_verify_key_route_permission(self):
        self.assertEqual(classify_route("POST", "/api/subscriptions/verify-key"), ("action", "price.write"))


if __name__ == "__main__":
    unittest.main()
