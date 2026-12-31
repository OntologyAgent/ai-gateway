"""#241 用对话查价格表、订阅与跟踪提案：双线一致、权限裁剪、摘要边界与展示上限测试。

覆盖 AC-1 至 AC-3：
- AC-1：ChatUI 只读工具查价格表、计价规则、官方草案、平台费、积分包、模型别名与接入点绑价，
  与页面同源接口逐项一致，输出结构化表格，缺参有中文提示，只读不改数据；
- AC-2：ChatUI 查订阅模板/实例、成本分摊（总览/周期/账单/分摊）与上游跟踪状态/来源/运行/提案摘要，
  与页面一致；提案只回摘要，不含原始拟改字段、快照正文与证据摘录；只读不改数据；
- AC-3：角色矩阵下页面与对话可见范围一致，无权限/外部账号被拒且既有工具映射不回归；
- 展示上限：对话目录工具单次最多 200 行；页面带 limit 的目录接口上限 500（超限 422），
  别名与接入点绑价固定 500 行；价格表页面接口无 limit 参数默认返回全部。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from unittest import mock

from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.tracking import store as tracking_store
from tests.backend.portal_fixture import PortalTestBase

INTERNAL_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")
DENIED_ROLES = ("internal_member", "org_admin", "org_member", "machine")
PRICE_URL = "https://api-docs.deepseek.com/pricing/"
MODELS_URL = "https://api-docs.deepseek.com/models/"
SNAPSHOT_SENTINEL = "SECRET_SNAPSHOT_BODY_241"
PROPOSED_SENTINEL = "SECRET_PROPOSED_FIELDS_241"
EXCERPT_SENTINEL = "SECRET_EVIDENCE_EXCERPT_241"
RUN_ERROR_SENTINEL = "SECRET_RUN_TOKEN_241"
SOURCE_ERROR_SENTINEL = "source-secret-241"

AC_TOOL_ACTIONS = {
    # AC-1
    "list_prices": "config.read",
    "list_model_aliases": "config.read",
    "list_endpoint_price_bindings": "config.read",
    "list_price_rules": "config.read",
    "list_official_price_drafts": "config.read",
    "list_provider_fees": "config.read",
    "list_credit_packs": "config.read",
    "list_billing_plans": "config.read",
    # AC-2
    "list_subscription_templates": "config.read",
    "list_subscriptions": "config.read",
    "list_subscription_costs": "usage.summary.read",
    "tracking_status": "config.read",
    "list_tracking_sources": "config.read",
    "list_tracking_runs": "config.read",
    "list_change_proposals": "config.read",
}

PAGE_ROUTES = (
    ("/api/prices", "config.read"),
    ("/api/pricing/aliases", "config.read"),
    ("/api/pricing/endpoint-bindings", "config.read"),
    ("/api/pricing/rules", "config.read"),
    ("/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash", "config.read"),
    ("/api/pricing/fees", "config.read"),
    ("/api/pricing/credit-packs", "config.read"),
    ("/api/pricing/plans", "config.read"),
    ("/api/pricing/holdings", "config.read"),
    ("/api/pricing/subscription-templates", "config.read"),
    ("/api/subscriptions", "config.read"),
    ("/api/costs/periods", "usage.summary.read"),
    ("/api/costs/subscription-bills?period=2026-12", "usage.summary.read"),
    ("/api/costs/allocation?period=2026-12&group_by=org", "usage.summary.read"),
    ("/api/tracking/overview", "config.read"),
    ("/api/tracking/providers", "config.read"),
    ("/api/tracking/runs?limit=10", "config.read"),
    ("/api/tracking/proposals?status=pending&limit=20", "config.read"),
)

ADMIN_TABLES = (
    "model_prices", "price_rules", "model_aliases", "endpoint_price_bindings",
    "provider_fees", "provider_credit_packs", "billing_plans", "billing_plan_holdings",
    "subscription_bindings", "billing_periods", "subscription_cost_bills",
    "cost_allocation_runs", "cost_allocation_lines", "subscription_usage_daily",
    "pricing_changes", "tracking_proposals", "tracking_proposal_evidence",
    "tracking_proposal_revisions", "tracking_events", "tracking_runs",
    "tracking_run_items", "tracking_sources", "tracking_snapshots",
)


class ChatQueryConsistencyBase(PortalTestBase):
    """带代表性的价格/订阅/成本/跟踪数据与各角色账号的共享夹具。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.role_accounts = {
            "platform_admin": self.root_id,
            "ops": self.create_internal_account("rt-ops-241", "ops"),
            "cost_admin": self.create_internal_account("rt-cost-241", "cost_admin"),
            "internal_readonly": self.create_internal_account("rt-readonly-241", "internal_readonly"),
            "internal_member": self.create_internal_account("rt-member-241", "internal_member"),
            "machine": self.create_internal_account("rt-machine-241", "machine"),
            "org_admin": self.create_internal_account("rt-orgadmin-241", "org_admin"),
            "org_member": self.create_internal_account("rt-orgmember-241", "org_member"),
        }
        self._seed_registry()
        self._seed_usage_events()
        self._seed_accounting_data()
        self._seed_tracking_data()

    # ── 数据夹具 ────────────────────────────────────────────

    def _seed_registry(self) -> None:
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute("ALTER TABLE providers ADD COLUMN type TEXT")
            conn.execute(
                "INSERT OR REPLACE INTO providers (id, name, enabled, type)"
                " VALUES ('deepseek', 'DeepSeek', 1, 'deepseek')"
            )
            conn.execute(
                "INSERT INTO endpoints (id, provider_id, model_name, native_format, priority, enabled)"
                " VALUES ('e-deepseek', 'deepseek', 'deepseek-flash', 'openai_chat', 10, 1)"
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_usage_events(self) -> None:
        conn = sqlite3.connect(self.usage)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS usage_events ("
                " request_id TEXT PRIMARY KEY, ts TEXT, provider TEXT, model TEXT, endpoint_id TEXT,"
                " org_id TEXT, project_id TEXT, application_id TEXT, tool_id TEXT, virtual_key_id TEXT,"
                " subject_id TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER,"
                " cached_tokens INTEGER, usage_state TEXT)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "req-241", "2026-12-10T03:00:00Z", "p-a", "m-alpha", "e-alpha-chat",
                    "org-a", "p-a", "", "", "k-a", "sub-a", 200, 1000, 500, 0, "captured",
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_accounting_data(self) -> None:
        ts = "2026-01-01T00:00:00Z"
        conn = sqlite3.connect(self.admin)
        try:
            conn.execute(
                "INSERT INTO model_prices (id, version, provider_id, model, native_format, currency,"
                " input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros,"
                " effective_from, effective_to, note, created_at, change_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "price-alpha", 1, "p-a", "m-alpha", "openai_chat", "USD",
                    300000, 1200000, 6000, None, ts, None, "价格哨兵-241", ts, "chg-241",
                ),
            )
            conn.execute(
                "INSERT INTO price_rules (id, version, provider_id, model, native_format, currency,"
                " effective_from, effective_to, base_price_id, pricing_model_type, rule_json, note,"
                " created_at, change_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "rule-alpha", 1, "p-a", "m-alpha", "openai_chat", "USD",
                    ts, None, "price-alpha", "rule_set",
                    json.dumps({"include_base_price": True, "modifiers": [
                        {"id": "offpeak", "effect": "multiply", "params": {"numerator": 1, "denominator": 2}}
                    ]}, ensure_ascii=False),
                    "规则哨兵-241", ts, "chg-241",
                ),
            )
            conn.execute(
                "INSERT INTO model_aliases (alias, actual_model, price_model, enabled, note,"
                " created_at, updated_at, change_id) VALUES (?,?,?,?,?,?,?,?)",
                ("alpha-alias", "m-alpha", "m-alpha", 1, "别名哨兵-241", ts, ts, "chg-241"),
            )
            conn.execute(
                "INSERT INTO endpoint_price_bindings (endpoint_id, price_id, note, created_at,"
                " updated_at, change_id) VALUES (?,?,?,?,?,?)",
                ("e-alpha-chat", "price-alpha", "绑价哨兵-241", ts, ts, "chg-241"),
            )
            conn.execute(
                "INSERT INTO provider_fees (id, version, provider_id, name, fee_type, basis, currency,"
                " effective_from, effective_to, condition_json, effect_json, charge_to, stack_group, note,"
                " created_at, change_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "fee-alpha", 1, "p-a", "Alpha 平台费", "platform_fee", "topup_amount", "USD",
                    ts, None, json.dumps({"payment_method": "card"}), json.dumps({"percentage": "5"}),
                    "on_top", "alpha", "平台费哨兵-241", ts, "chg-241",
                ),
            )
            conn.execute(
                "INSERT INTO provider_credit_packs (id, version, provider_id, kind, name, currency,"
                " effective_from, effective_to, price_json, credits_json, validity_json, limits_json,"
                " eligibility_json, application_json, refund_json, note, created_at, change_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "pack-alpha", 1, "p-a", "pack", "Alpha 积分包", "USD",
                    ts, None, json.dumps({"price_micros": 1000000}), json.dumps({"mode": "fixed", "credits": 1000}),
                    json.dumps({"months": 12}), json.dumps({}), json.dumps({}), json.dumps({}),
                    json.dumps({"refundable": True}), "积分包哨兵-241", ts, "chg-241",
                ),
            )
            conn.execute(
                "INSERT INTO billing_plans (id, version, provider_id, product_line, name, tier, currency,"
                " effective_from, effective_to, price_json, quotas_json, credit_charge_json,"
                " rate_limits_json, overage_json, eligibility_json, note, created_at, change_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "plan-alpha", 1, "p-a", "alpha_line", "Alpha 套餐", "lite", "USD",
                    ts, None, json.dumps({"cycle": "month", "price_micros": 1000000}),
                    json.dumps({"pools": [{"id": "monthly", "credits": 1000, "window": "month",
                                           "reset": "billing_cycle", "shared": True}]}),
                    json.dumps({"mode": "coefficient", "coefficient": "1"}),
                    json.dumps({"allowed_models": ["m-alpha"]}),
                    json.dumps({"mode": "wait", "wait_for": "month"}),
                    json.dumps({"key_isolation": "shared"}),
                    "套餐哨兵-241", ts, "chg-241",
                ),
            )
            conn.execute(
                "INSERT INTO billing_plan_holdings (id, provider_id, plan_id, plan_version,"
                " provider_account_ref, starts_at, ends_at, paid_amount_micros, currency, auto_renew,"
                " status, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "hold-alpha", "p-a", "plan-alpha", 1, "acct-241",
                    "2026-12-01T00:00:00Z", None, 1000000, "USD", 0, "active", "测试订阅-241", ts, ts,
                ),
            )
            conn.execute(
                "INSERT INTO subscription_bindings (holding_id, scope_kind, scope_value, created_at)"
                " VALUES (?,?,?,?)",
                ("hold-alpha", "provider_id", "p-a", ts),
            )
            conn.execute(
                "INSERT INTO billing_periods (period, day_offset_minutes, status, locked_at,"
                " locked_by, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                ("2026-12", 0, "open", None, None, "账期-241", ts, ts),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_tracking_data(self) -> None:
        now = "2026-12-17T00:00:00Z"
        tracking_store.sync_template_sources(
            str(self.admin), "deepseek",
            [
                {"source_id": "pricing", "kind": "price", "url": PRICE_URL,
                 "label": "DeepSeek 定价", "extract_hint": "", "enabled_by_default": True},
                {"source_id": "models", "kind": "model", "url": MODELS_URL,
                 "label": "DeepSeek 模型", "extract_hint": "", "enabled_by_default": False},
            ],
            now_iso=now,
        )
        snapshot_id = tracking_store.save_snapshot(
            str(self.admin), provider_id="deepseek", source_id="pricing", url=PRICE_URL,
            fetched_at=now, content_hash="hash-241", raw_hash="raw-241", http_status=200,
            content_type="text/html", title="DeepSeek 定价",
            text_content=SNAPSHOT_SENTINEL + " 整页原文", raw_body=(SNAPSHOT_SENTINEL).encode(),
            now_iso=now,
        )
        self.price_proposal_id = tracking_store.persist_finding(
            str(self.admin), provider_id="deepseek",
            finding={
                "change_type": "price", "change_level": "warning",
                "logical_key": "price|deepseek|price-alpha-241",
                "title": "DeepSeek 输入价格调整", "logical_key_hint": "m-alpha",
                "summary": "输入单价调整摘要-241",
                "proposed_fields": {"marker": PROPOSED_SENTINEL, "input_price_micros": 250000},
                "effective_from": "2027-01-01T00:00:00+08:00", "effective_to": None,
                "confidence": 0.9, "requires_review": False, "target_op": "price.publish",
                "evidence": [{"excerpt": EXCERPT_SENTINEL, "url": PRICE_URL, "source_id": "pricing"}],
            },
            source={"source_id": "pricing", "url": PRICE_URL}, snapshot_id=snapshot_id,
            observed_at=now, now_iso=now, analysis_mode="llm",
            analysis_model="deepseek-flash", prompt_version="tracking-v1",
        )["proposal_id"]
        tracking_store.persist_finding(
            str(self.admin), provider_id="deepseek",
            finding={
                "change_type": "model", "change_level": "info",
                "logical_key": "model|deepseek|new-model-241",
                "title": "DeepSeek 新模型提醒", "logical_key_hint": "deepseek-v5",
                "summary": "新增模型摘要-241",
                "proposed_fields": {"marker": PROPOSED_SENTINEL + "-2"},
                "effective_from": None, "effective_to": None,
                "confidence": 0.8, "requires_review": False, "target_op": "endpoint.upsert",
                "evidence": [{"excerpt": EXCERPT_SENTINEL, "url": MODELS_URL, "source_id": "models"}],
            },
            source={"source_id": "models", "url": MODELS_URL}, snapshot_id=snapshot_id,
            observed_at="2026-12-17T00:00:02Z", now_iso="2026-12-17T00:00:02Z",
            analysis_mode="rule", analysis_model=None, prompt_version=None,
        )
        tracking_store.create_run(
            str(self.admin), "tr_241", trigger="scheduled", triggered_by="system",
            now_iso=now, provider_count=1, source_count=1,
        )
        tracking_store.add_run_item(
            str(self.admin), "tr_241", "deepseek", "pricing", status="failed",
            http_status=502, error=f"timeout: token={RUN_ERROR_SENTINEL} owner@example.com",
        )
        tracking_store.finish_run(
            str(self.admin), "tr_241", status="completed", changed_count=0, failed_count=1,
            analysis_mode=None, error_summary=f"失败摘要 token={RUN_ERROR_SENTINEL}", now_iso=now,
        )
        tracking_store.update_source_failure(
            str(self.admin), "deepseek", "pricing", checked_at=now,
            error=f"http_error: {SOURCE_ERROR_SENTINEL} owner@example.com",
            http_status=502, now_iso=now,
        )

    # ── 通用助手 ────────────────────────────────────────────

    def _use_role(self, role: str) -> None:
        account_id = self.role_accounts.get(role, self.root_id)
        self.use_account(account_id, "internal")

    def _dispatch(self, name: str, args: dict | None = None, role: str = "platform_admin") -> dict:
        result = chat_tools.dispatch(name, args or {}, role=role)
        self.assertIsInstance(result, dict, name)
        return result

    async def _page(self, path: str, expected_status: int = 200) -> dict:
        response = await self.client.get(path)
        self.assertEqual(response.status_code, expected_status, (path, response.text))
        return response.json()

    def _snapshot_dbs(self) -> dict:
        targets = (
            (str(self.admin), ADMIN_TABLES),
            (str(self.usage), ("usage_events", "usage_daily")),
            (str(self.registry), ("providers", "endpoints", "settings")),
        )
        result: dict = {}
        for path, tables in targets:
            conn = sqlite3.connect(path)
            try:
                for table in tables:
                    exists = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone()
                    if not exists:
                        continue
                    rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                    blob = json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str)
                    result[table] = (len(rows), hashlib.sha256(blob.encode("utf-8")).hexdigest())
            finally:
                conn.close()
        return result

    def _assert_a2ui_table(self, tool: str, result: dict) -> None:
        blocks, diagnostics = chat_a2ui.blocks_for_tool(tool, result, "t241")
        self.assertEqual(diagnostics, [], tool)
        self.assertTrue(blocks, tool)
        self.assertIn("Table", {block.get("component") for block in blocks}, tool)

    def _seed_many_catalog_rows(self, count: int) -> None:
        ts = "2026-01-01T00:00:00Z"
        conn = sqlite3.connect(self.admin)
        try:
            for table in (
                "model_prices", "price_rules", "model_aliases", "endpoint_price_bindings",
                "provider_fees", "provider_credit_packs", "billing_plans",
            ):
                conn.execute(f"DELETE FROM {table}")
            conn.executemany(
                "INSERT INTO model_prices (id, version, provider_id, model, native_format, currency,"
                " input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros,"
                " effective_from, effective_to, note, created_at, change_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        f"price-{i:03d}", 1, "p-a", f"m-{i:03d}", "openai_chat", "USD",
                        100000, 200000, 0, None, ts, None, None, ts, "chg-241",
                    )
                    for i in range(count)
                ],
            )
            conn.executemany(
                "INSERT INTO price_rules (id, version, provider_id, model, native_format, currency,"
                " effective_from, effective_to, base_price_id, pricing_model_type, rule_json, note,"
                " created_at, change_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        f"rule-{i:03d}", 1, "p-a", f"m-{i:03d}", "openai_chat", "USD",
                        ts, None, f"price-{i:03d}", "rule_set",
                        json.dumps({"include_base_price": True}), None, ts, "chg-241",
                    )
                    for i in range(count)
                ],
            )
            conn.executemany(
                "INSERT INTO model_aliases (alias, actual_model, price_model, enabled, note,"
                " created_at, updated_at, change_id) VALUES (?,?,?,?,?,?,?,?)",
                [
                    (f"alias-{i:03d}", f"m-{i:03d}", "", 1, None, ts, ts, "chg-241")
                    for i in range(count)
                ],
            )
            conn.executemany(
                "INSERT INTO endpoint_price_bindings (endpoint_id, price_id, note, created_at,"
                " updated_at, change_id) VALUES (?,?,?,?,?,?)",
                [
                    (f"ep-{i:03d}", f"price-{i:03d}", None, ts, ts, "chg-241")
                    for i in range(count)
                ],
            )
            conn.executemany(
                "INSERT INTO provider_fees (id, version, provider_id, name, fee_type, basis, currency,"
                " effective_from, effective_to, condition_json, effect_json, charge_to, stack_group, note,"
                " created_at, change_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        f"fee-{i:03d}", 1, "p-a", f"Fee {i:03d}", "platform_fee", "topup_amount", "USD",
                        ts, None, "{}", json.dumps({"percentage": "1"}), "on_top", "g", None, ts, "chg-241",
                    )
                    for i in range(count)
                ],
            )
            conn.executemany(
                "INSERT INTO provider_credit_packs (id, version, provider_id, kind, name, currency,"
                " effective_from, effective_to, price_json, credits_json, validity_json, limits_json,"
                " eligibility_json, application_json, refund_json, note, created_at, change_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        f"pack-{i:03d}", 1, "p-a", "pack", f"Pack {i:03d}", "USD",
                        ts, None, json.dumps({"price_micros": 1000000}),
                        json.dumps({"mode": "fixed", "credits": 100}), json.dumps({"months": 1}),
                        "{}", "{}", "{}", "{}", None, ts, "chg-241",
                    )
                    for i in range(count)
                ],
            )
            conn.executemany(
                "INSERT INTO billing_plans (id, version, provider_id, product_line, name, tier, currency,"
                " effective_from, effective_to, price_json, quotas_json, credit_charge_json,"
                " rate_limits_json, overage_json, eligibility_json, note, created_at, change_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        f"plan-{i:03d}", 1, "p-a", "alpha_line", f"Plan {i:03d}", "lite", "USD",
                        ts, None, json.dumps({"cycle": "month", "price_micros": 1000000}),
                        json.dumps({"pools": []}), json.dumps({"mode": "api_price"}),
                        json.dumps({"allowed_models": ["m-alpha"]}), "{}", "{}", None, ts, "chg-241",
                    )
                    for i in range(count)
                ],
            )
            conn.commit()
        finally:
            conn.close()


class ChatPricingSubscriptionTrackingConsistencyTests(ChatQueryConsistencyBase):
    async def test_ac1_price_catalog_tools_match_page_with_structured_tables_and_read_only(self) -> None:
        self._use_role("platform_admin")
        before = self._snapshot_dbs()

        checks = (
            ("list_prices", {}, "/api/prices", "prices"),
            ("list_model_aliases", {}, "/api/pricing/aliases", "aliases"),
            ("list_endpoint_price_bindings", {}, "/api/pricing/endpoint-bindings", "bindings"),
            ("list_price_rules", {}, "/api/pricing/rules", "rules"),
            ("list_provider_fees", {}, "/api/pricing/fees", "fees"),
            ("list_credit_packs", {}, "/api/pricing/credit-packs", "packs"),
            ("list_billing_plans", {}, "/api/pricing/plans", "plans"),
        )
        for tool_name, args, path, key in checks:
            tool_result = self._dispatch(tool_name, args)
            self.assertTrue(tool_result.get("ok"), (tool_name, tool_result))
            page_body = await self._page(path)
            self.assertEqual(tool_result[key], page_body[key], tool_name)
            self.assertEqual(tool_result["total"], len(page_body[key]), tool_name)
            self._assert_a2ui_table(tool_name, tool_result)
            page_row = page_body[key][0]
            tool_row = tool_result[key][0]
            self.assertEqual(tool_row["id"] if "id" in tool_row else tool_row.get("alias", tool_row.get("endpoint_id")),
                             page_row["id"] if "id" in page_row else page_row.get("alias", page_row.get("endpoint_id")),
                             tool_name)

        plans_with_holdings = self._dispatch("list_billing_plans", {"holdings": True})
        self.assertTrue(plans_with_holdings.get("ok"), plans_with_holdings)
        holdings_page = await self._page("/api/pricing/holdings")
        self.assertEqual(plans_with_holdings["holdings"], holdings_page["holdings"])
        self.assertEqual(plans_with_holdings["holdings_total"], len(holdings_page["holdings"]))
        self.assertGreaterEqual(plans_with_holdings["holdings_total"], 1)

        # 关键字段哨兵：价格、规则、别名、绑价、平台费、积分包、套餐均可查到
        prices_json = json.dumps(self._dispatch("list_prices"), ensure_ascii=False)
        self.assertIn("价格哨兵-241", prices_json)
        self.assertIn("规则哨兵-241", json.dumps(self._dispatch("list_price_rules"), ensure_ascii=False))
        self.assertIn("别名哨兵-241", json.dumps(self._dispatch("list_model_aliases"), ensure_ascii=False))
        self.assertIn("绑价哨兵-241", json.dumps(self._dispatch("list_endpoint_price_bindings"), ensure_ascii=False))
        self.assertIn("平台费哨兵-241", json.dumps(self._dispatch("list_provider_fees"), ensure_ascii=False))
        self.assertIn("积分包哨兵-241", json.dumps(self._dispatch("list_credit_packs"), ensure_ascii=False))
        self.assertIn("套餐哨兵-241", json.dumps(self._dispatch("list_billing_plans"), ensure_ascii=False))

        self.assertEqual(self._snapshot_dbs(), before)

    async def test_ac1_official_price_drafts_summary_matches_page_and_missing_parameters_prompt(self) -> None:
        self._use_role("platform_admin")
        before = self._snapshot_dbs()
        args = {"provider_id": "deepseek", "model": "deepseek-flash"}
        with mock.patch("server.pricing.service.utc_now_iso", return_value="2026-12-30T00:00:00Z"):
            tool_result = self._dispatch("list_official_price_drafts", args)
            page_body = await self._page("/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash")
        self.assertTrue(tool_result.get("ok"), tool_result)
        self.assertGreaterEqual(tool_result["total"], 1)
        page_drafts = {draft["draft_id"]: draft for draft in page_body["drafts"]}
        self.assertEqual(len(tool_result["drafts"]), len(page_body["drafts"]))
        for summary in tool_result["drafts"]:
            page_draft = page_drafts[summary["draft_id"]]
            self.assertEqual(summary["source"], page_draft["source"])
            self.assertEqual(summary["match"], page_draft["match"])
            self.assertEqual(summary["needs_review"], page_draft["needs_review"])
            self.assertEqual(summary["review_reasons"], page_draft["review_reasons"])
            self.assertEqual(summary["unmodeled_terms"], page_draft["unmodeled_terms"])
            for part in ("base_price", "rule"):
                summary_part = summary.get(part)
                page_part = page_draft.get(part)
                if page_part is None:
                    self.assertIsNone(summary_part, part)
                    continue
                self.assertIsNotNone(summary_part, part)
                fields = page_part["fields"]
                for key in ("mode", "entry_id", "latest_version", "suggested_effective_from"):
                    self.assertEqual(summary_part[key], page_part[key], (part, key))
                for key in ("provider_id", "model", "native_format", "currency", "note"):
                    self.assertEqual(summary_part[key], fields.get(key), (part, key))
                if part == "base_price":
                    for key in (
                        "input_price_micros", "output_price_micros",
                        "cache_read_price_micros", "cache_write_price_micros",
                    ):
                        self.assertEqual(summary_part[key], fields.get(key), key)
                else:
                    for key in ("base_price_id", "pricing_model_type"):
                        self.assertEqual(summary_part[key], fields.get(key), key)
                    rule_obj = fields["rule_json"] if isinstance(fields["rule_json"], dict) else {}
                    components = rule_obj.get("components")
                    modifiers = rule_obj.get("modifiers")
                    self.assertEqual(summary_part["rule_keys"], sorted(str(key) for key in rule_obj))
                    self.assertEqual(
                        summary_part["rule_component_count"],
                        len(components) if isinstance(components, list) else 0,
                    )
                    self.assertEqual(
                        summary_part["rule_modifier_count"],
                        len(modifiers) if isinstance(modifiers, list) else 0,
                    )
            blob = json.dumps(summary, ensure_ascii=False)
            self.assertNotIn('"fields"', blob)
            self.assertNotIn('"rule_json"', blob)
        self._assert_a2ui_table("list_official_price_drafts", tool_result)

        # 缺参提示：缺 provider_id / 缺 model 都给出可理解的中文参数提示
        for bad_args, field_hint in (
            ({"model": "deepseek-flash"}, "provider_id"),
            ({"provider_id": "deepseek"}, "model"),
            ({}, "provider_id"),
        ):
            missing = self._dispatch("list_official_price_drafts", bad_args)
            self.assertFalse(missing.get("ok"), bad_args)
            self.assertIn(field_hint, missing["error"])
            self.assertIn("必填", missing["error"])
        page_missing_model = await self.client.get("/api/pricing/official-drafts?provider_id=deepseek")
        self.assertEqual(page_missing_model.status_code, 422)
        self.assertEqual(page_missing_model.json()["field"], "model")
        self.assertIn("model 必填", page_missing_model.json()["detail"])
        page_missing_provider = await self.client.get("/api/pricing/official-drafts?model=deepseek-flash")
        self.assertEqual(page_missing_provider.status_code, 422)
        self.assertEqual(page_missing_provider.json()["field"], "provider_id")
        self.assertIn("provider_id 必填", page_missing_provider.json()["detail"])

        self.assertEqual(self._snapshot_dbs(), before)

    async def test_ac2_subscription_and_cost_tools_match_page_and_read_only(self) -> None:
        self._use_role("platform_admin")
        before = self._snapshot_dbs()

        templates_tool = self._dispatch("list_subscription_templates")
        self.assertTrue(templates_tool.get("ok"), templates_tool)
        templates_page = await self._page("/api/pricing/subscription-templates")
        self.assertEqual(templates_tool["templates"], templates_page["templates"])
        self.assertEqual(templates_tool["template_version"], templates_page["template_version"])
        self.assertEqual(templates_tool["total"], len(templates_page["templates"]))
        self._assert_a2ui_table("list_subscription_templates", templates_tool)

        subs_tool = self._dispatch("list_subscriptions")
        self.assertTrue(subs_tool.get("ok"), subs_tool)
        subs_page = await self._page("/api/subscriptions")
        self.assertEqual(subs_tool["subscriptions"], subs_page["subscriptions"])
        self.assertEqual(subs_tool["total"], len(subs_page["subscriptions"]))
        self.assertEqual([row["id"] for row in subs_tool["subscriptions"]], ["hold-alpha"])
        self._assert_a2ui_table("list_subscriptions", subs_tool)

        overview = self._dispatch(
            "list_subscription_costs", {"period": "2026-12", "view": "overview", "group_by": "org"}
        )
        self.assertTrue(overview.get("ok"), overview)
        self.assertEqual(overview["period"], "2026-12")
        self.assertEqual(overview["group_by"], "org")
        self._assert_a2ui_table("list_subscription_costs", overview)

        periods_page = await self._page("/api/costs/periods")
        period_keys = ("period", "status", "day_offset_minutes", "explicit_bills", "summary")
        self.assertEqual(
            [{k: row.get(k) for k in period_keys} for row in overview["periods"]],
            [{k: row.get(k) for k in period_keys} for row in periods_page["periods"]],
        )
        periods_view = self._dispatch("list_subscription_costs", {"view": "periods"})
        self.assertTrue(periods_view.get("ok"), periods_view)
        self.assertEqual(
            [{k: row.get(k) for k in period_keys} for row in periods_view["periods"]],
            [{k: row.get(k) for k in period_keys} for row in periods_page["periods"]],
        )

        bills_page = await self._page("/api/costs/subscription-bills?period=2026-12")
        self.assertEqual(overview["bills"]["period"], bills_page["period"])
        self.assertEqual(overview["bills"]["status"], bills_page["status"])
        self.assertEqual(overview["bills"]["bills"], bills_page["bills"])
        self.assertGreaterEqual(len(bills_page["bills"]), 1)
        bills_view = self._dispatch("list_subscription_costs", {"period": "2026-12", "view": "bills"})
        self.assertTrue(bills_view.get("ok"), bills_view)
        self.assertEqual(bills_view["bills"], bills_page["bills"])
        self.assertEqual(bills_view["period"], bills_page["period"])
        self.assertEqual(bills_view["status"], bills_page["status"])
        self._assert_a2ui_table("list_subscription_costs", bills_view)

        allocation_page = await self._page("/api/costs/allocation?period=2026-12&group_by=org")
        self.assertEqual(overview["allocation"]["period"], allocation_page["period"])
        self.assertEqual(overview["allocation"]["status"], allocation_page["status"])
        self.assertEqual(overview["allocation"]["summary"], allocation_page["summary"])
        self.assertEqual(overview["allocation"]["lines"], allocation_page["lines"])
        self.assertGreaterEqual(len(allocation_page["lines"]), 1)
        self.assertNotIn("all_lines", overview["allocation"])
        allocation_view = self._dispatch(
            "list_subscription_costs", {"period": "2026-12", "view": "allocation", "group_by": "org"}
        )
        self.assertTrue(allocation_view.get("ok"), allocation_view)
        self.assertEqual(allocation_view["lines"], allocation_page["lines"])
        self.assertEqual(allocation_view["summary"], allocation_page["summary"])
        self.assertNotIn("all_lines", allocation_view)
        self._assert_a2ui_table("list_subscription_costs", allocation_view)

        self.assertEqual(self._snapshot_dbs(), before)

    async def test_ac2_tracking_tools_match_page_and_proposal_summary_boundary(self) -> None:
        self._use_role("platform_admin")
        before = self._snapshot_dbs()

        status_tool = self._dispatch("tracking_status", {"latest": 5})
        self.assertTrue(status_tool.get("ok"), status_tool)
        overview_page = await self._page("/api/tracking/overview")
        self.assertEqual(status_tool["pending"], overview_page["pending"])
        self.assertEqual(
            [row["id"] for row in status_tool["latest_proposals"]],
            [row["id"] for row in overview_page["latest_proposals"]],
        )
        run_keys = (
            "run_id", "started_at", "finished_at", "trigger", "status", "provider_count",
            "source_count", "changed_count", "failed_count", "analysis_mode", "triggered_by",
        )
        self.assertEqual(
            {k: status_tool["last_run"].get(k) for k in run_keys},
            {k: overview_page["last_run"].get(k) for k in run_keys},
        )
        self._assert_a2ui_table("tracking_status", status_tool)

        sources_tool = self._dispatch("list_tracking_sources")
        self.assertTrue(sources_tool.get("ok"), sources_tool)
        providers_page = await self._page("/api/tracking/providers")
        page_sources = {}
        for provider in providers_page["providers"]:
            for source in provider.get("sources") or []:
                page_sources[(provider["provider_id"], source["source_id"])] = (provider, source)
        self.assertEqual(len(sources_tool["sources"]), len(page_sources))
        for row in sources_tool["sources"]:
            provider, source = page_sources[(row["provider_id"], row["source_id"])]
            self.assertEqual(row["provider_name"], provider["name"])
            self.assertEqual(row["provider_enabled"], provider["enabled"])
            self.assertEqual(row["tracking_enabled"], provider["tracking_enabled"])
            self.assertEqual(row["scope_status"], provider["scope_status"])
            for key in (
                "kind", "label", "url", "enabled", "origin", "template_overridden",
                "last_checked_at", "last_changed_at", "last_http_status",
            ):
                self.assertEqual(row[key], source.get(key), (row["source_id"], key))
        self._assert_a2ui_table("list_tracking_sources", sources_tool)
        sources_blob = json.dumps(sources_tool, ensure_ascii=False)
        self.assertNotIn(SOURCE_ERROR_SENTINEL, sources_blob)
        self.assertNotIn("owner@example.com", sources_blob)
        self.assertTrue(any("已脱敏" in str(row.get("last_error") or "") for row in sources_tool["sources"]))

        runs_tool = self._dispatch("list_tracking_runs", {"limit": 10})
        self.assertTrue(runs_tool.get("ok"), runs_tool)
        runs_page = await self._page("/api/tracking/runs?limit=10")
        self.assertEqual(len(runs_tool["runs"]), len(runs_page["runs"]))
        for tool_run, page_run in zip(runs_tool["runs"], runs_page["runs"]):
            for key in run_keys:
                self.assertEqual(tool_run.get(key), page_run.get(key), key)
            self.assertEqual(
                [(item["provider_id"], item["source_id"], item["status"], item["http_status"])
                 for item in tool_run["items"]],
                [(item["provider_id"], item["source_id"], item["status"], item["http_status"])
                 for item in page_run["items"]],
            )
        runs_blob = json.dumps(runs_tool, ensure_ascii=False)
        self.assertNotIn(RUN_ERROR_SENTINEL, runs_blob)
        self.assertNotIn("owner@example.com", runs_blob)
        self._assert_a2ui_table("list_tracking_runs", runs_tool)

        proposals_tool = self._dispatch("list_change_proposals", {"status": "pending", "limit": 20})
        self.assertTrue(proposals_tool.get("ok"), proposals_tool)
        proposals_page = await self._page("/api/tracking/proposals?status=pending&limit=20")
        page_by_id = {row["id"]: row for row in proposals_page["proposals"]}
        self.assertEqual({row["id"] for row in proposals_tool["proposals"]}, set(page_by_id))
        expected_keys = {
            "id", "provider_id", "change_type", "change_level", "title", "status", "target_op",
            "summary", "requires_review", "effective_from", "effective_to", "confidence",
            "merge_count", "first_seen_at", "last_seen_at", "updated_at", "applied_change_id",
            "decision_reason", "evidence_urls",
        }
        for row in proposals_tool["proposals"]:
            page_row = page_by_id[row["id"]]
            self.assertEqual(set(row), expected_keys)
            for key in (
                "provider_id", "change_type", "change_level", "title", "status", "target_op",
                "effective_from", "effective_to", "confidence", "merge_count",
                "first_seen_at", "last_seen_at", "updated_at", "applied_change_id",
                "decision_reason",
            ):
                self.assertEqual(row[key], page_row.get(key), key)
            self.assertEqual(row["summary"], page_row["payload"]["summary"])
            self.assertEqual(row["requires_review"], page_row["payload"]["requires_review"])
        self._assert_a2ui_table("list_change_proposals", proposals_tool)
        proposals_blob = json.dumps(proposals_tool, ensure_ascii=False)
        for marker in (PROPOSED_SENTINEL, SNAPSHOT_SENTINEL, EXCERPT_SENTINEL, "payload_json", "proposed_fields", '"excerpt"'):
            self.assertNotIn(marker, proposals_blob)
        for marker in (PROPOSED_SENTINEL, SNAPSHOT_SENTINEL, EXCERPT_SENTINEL, "payload_json", "proposed_fields"):
            self.assertNotIn(marker, json.dumps(status_tool, ensure_ascii=False))
        # 提案详情仍在跟踪页，对话只给摘要
        detail = await self._page(f"/api/tracking/proposals/{self.price_proposal_id}")
        detail_blob = json.dumps(detail, ensure_ascii=False)
        self.assertIn(PROPOSED_SENTINEL, detail_blob)
        self.assertIn(EXCERPT_SENTINEL, detail_blob)

        price_row = next(row for row in proposals_tool["proposals"] if row["id"] == self.price_proposal_id)
        self.assertEqual(price_row["summary"], "输入单价调整摘要-241")
        self.assertTrue(price_row["evidence_urls"])

        self.assertEqual(self._snapshot_dbs(), before)

    async def test_ac1_ac2_display_limit_chat_200_vs_page_500_boundary(self) -> None:
        self._use_role("platform_admin")
        self._seed_many_catalog_rows(501)

        chat_checks = (
            ("list_prices", "prices", "price-000"),
            ("list_model_aliases", "aliases", "alias-000"),
            ("list_endpoint_price_bindings", "bindings", "ep-000"),
            ("list_price_rules", "rules", "rule-000"),
            ("list_provider_fees", "fees", "fee-000"),
            ("list_credit_packs", "packs", "pack-000"),
            ("list_billing_plans", "plans", "plan-000"),
        )
        for tool_name, key, first_id in chat_checks:
            result = self._dispatch(tool_name)
            self.assertTrue(result.get("ok"), (tool_name, result))
            self.assertEqual(len(result[key]), 200, tool_name)
            self.assertEqual(result["total"], 200, tool_name)
            first_row = result[key][0]
            actual_first = first_row.get(key[:-1] if key != "prices" else "id")
            if key == "aliases":
                actual_first = first_row["alias"]
            elif key == "bindings":
                actual_first = first_row["endpoint_id"]
            else:
                actual_first = first_row["id"]
            self.assertEqual(actual_first, first_id, tool_name)

        # 页面带 limit 的目录接口上限 500，超过 500 返回 422；别名与接入点绑价固定 500 行
        page_rules = await self._page("/api/pricing/rules?limit=500")
        self.assertEqual(len(page_rules["rules"]), 500)
        chat_rules = self._dispatch("list_price_rules")["rules"]
        self.assertEqual(page_rules["rules"][:200], chat_rules)
        rules_too_many = await self.client.get("/api/pricing/rules?limit=501")
        self.assertEqual(rules_too_many.status_code, 422)
        self.assertEqual(rules_too_many.json()["error"], "invalid_limit")
        self.assertEqual(rules_too_many.json()["detail"], "limit 必须在 1 到 500 之间")

        page_fees = await self._page("/api/pricing/fees?limit=500")
        self.assertEqual(len(page_fees["fees"]), 500)
        self.assertEqual(page_fees["fees"][:200], self._dispatch("list_provider_fees")["fees"])
        fees_too_many = await self.client.get("/api/pricing/fees?limit=501")
        self.assertEqual(fees_too_many.status_code, 422)
        self.assertEqual(fees_too_many.json()["error"], "invalid_limit")
        self.assertEqual(fees_too_many.json()["detail"], "limit 必须在 1 到 500 之间")

        page_packs = await self._page("/api/pricing/credit-packs?limit=500")
        self.assertEqual(len(page_packs["packs"]), 500)
        self.assertEqual(page_packs["packs"][:200], self._dispatch("list_credit_packs")["packs"])
        packs_too_many = await self.client.get("/api/pricing/credit-packs?limit=501")
        self.assertEqual(packs_too_many.status_code, 422)
        self.assertEqual(packs_too_many.json()["error"], "invalid_limit")

        page_plans = await self._page("/api/pricing/plans?limit=500")
        self.assertEqual(len(page_plans["plans"]), 500)
        self.assertEqual(page_plans["plans"][:200], self._dispatch("list_billing_plans")["plans"])
        plans_too_many = await self.client.get("/api/pricing/plans?limit=501")
        self.assertEqual(plans_too_many.status_code, 422)
        self.assertEqual(plans_too_many.json()["error"], "invalid_limit")

        page_aliases = await self._page("/api/pricing/aliases")
        self.assertEqual(len(page_aliases["aliases"]), 500)
        self.assertEqual(page_aliases["aliases"][:200], self._dispatch("list_model_aliases")["aliases"])

        page_bindings = await self._page("/api/pricing/endpoint-bindings")
        self.assertEqual(len(page_bindings["bindings"]), 500)
        self.assertEqual(page_bindings["bindings"][:200], self._dispatch("list_endpoint_price_bindings")["bindings"])

        # 价格表页面接口无 limit 参数，默认返回全部 501 行；对话仍按 200 行截断，前 200 行一致
        page_prices = await self._page("/api/prices")
        self.assertEqual(len(page_prices["prices"]), 501)
        self.assertEqual(page_prices["prices"][:200], self._dispatch("list_prices")["prices"])

    async def test_ac3_role_matrix_chat_and_page_visibility_consistent(self) -> None:
        for role in perm.ROLES:
            for tool_name, action in AC_TOOL_ACTIONS.items():
                self.assertEqual(
                    chat_routes._tool_allowed(role, tool_name, {}),
                    perm.evaluate(role, action).allowed,
                    (role, tool_name),
                )
        declared_names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertEqual(len(chat_tools.DECLARATIONS), len(perm.READ_TOOL_ACTIONS))
        self.assertEqual(len(chat_tools.DECLARATIONS), len(chat_tools.READ_TOOLS))
        self.assertEqual(set(declared_names), {item["name"] for item in chat_tools.READ_TOOLS})
        self.assertEqual(len(declared_names), len(set(declared_names)))
        self.assertEqual(set(perm.READ_TOOL_ACTIONS), set(declared_names))
        self.assertEqual({item["name"] for item in chat_tools.DECLARATIONS}, set(perm.READ_TOOL_ACTIONS))
        declared = {item["name"] for item in chat_tools.DECLARATIONS}
        for tool_name, action in AC_TOOL_ACTIONS.items():
            self.assertIn(tool_name, declared)
            self.assertEqual(perm.tool_action(tool_name), action)
            self.assertEqual(perm.READ_TOOL_ACTIONS[tool_name], action)
        for path, action in PAGE_ROUTES:
            method_path = path.split("?")[0]
            self.assertEqual(perm.classify_route("GET", method_path), ("action", action), path)

        for role in INTERNAL_ROLES:
            self._use_role(role)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, (role, info.text))
            tools = set(info.json()["tools"])
            for tool_name in AC_TOOL_ACTIONS:
                self.assertIn(tool_name, tools, (role, tool_name))
            for path, _ in PAGE_ROUTES:
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200, (role, path, response.text))
            prices_page = await self._page("/api/prices")
            prices_tool = self._dispatch("list_prices", role=role)
            self.assertTrue(prices_tool.get("ok"), (role, prices_tool))
            self.assertEqual(prices_tool["prices"], prices_page["prices"], role)
            subs_page = await self._page("/api/subscriptions")
            subs_tool = self._dispatch("list_subscriptions", role=role)
            self.assertTrue(subs_tool.get("ok"), (role, subs_tool))
            self.assertEqual(subs_tool["subscriptions"], subs_page["subscriptions"], role)
            proposals_page = await self._page("/api/tracking/proposals?status=pending&limit=20")
            proposals_tool = self._dispatch("list_change_proposals", {"status": "pending"}, role=role)
            self.assertTrue(proposals_tool.get("ok"), (role, proposals_tool))
            self.assertEqual(
                {row["id"] for row in proposals_tool["proposals"]},
                {row["id"] for row in proposals_page["proposals"]},
                role,
            )
            allowed = chat_routes.run_tool("list_prices", {}, role=role)
            self.assertTrue(allowed.get("ok"), (role, allowed))

        for role in DENIED_ROLES:
            self._use_role(role)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, (role, info.text))
            self.assertEqual(info.json()["action"], "chat.use", role)
            chat = await self.client.post("/api/chat", json={"message": "查询价格表"})
            self.assertEqual(chat.status_code, 403, (role, chat.text))
            self.assertEqual(chat.json()["action"], "chat.use", role)
            for path, action in PAGE_ROUTES:
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 403, (role, path, response.text))
                self.assertEqual(response.json()["action"], action, (role, path))
            for tool_name in AC_TOOL_ACTIONS:
                self.assertFalse(chat_routes._tool_allowed(role, tool_name, {}), (role, tool_name))
                denied = chat_routes.run_tool(tool_name, {}, role=role)
                self.assertFalse(denied.get("ok"), (role, tool_name))
                self.assertIn("权限", str(denied.get("error")), (role, tool_name))

    async def test_ac3_external_and_forbidden_roles_rejected_and_read_tools_unchanged(self) -> None:
        self.use_account(self.ext_id, "external")
        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.status_code, 403, info.text)
        self.assertEqual(info.json()["action"], "chat.use")
        chat = await self.client.post("/api/chat", json={"message": "查询订阅"})
        self.assertEqual(chat.status_code, 403, chat.text)
        self.assertEqual(chat.json()["action"], "chat.use")
        for path, action in PAGE_ROUTES:
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 403, (path, response.text))
            self.assertEqual(response.json()["action"], action, path)

        # 直接调用工具前先判权，越权不触达数据
        self._use_role("internal_member")
        with mock.patch.object(chat_tools, "dispatch", side_effect=AssertionError("越权时不应取数")) as mocked:
            for tool_name in ("list_prices", "list_subscription_costs", "list_change_proposals"):
                denied = chat_routes.run_tool(tool_name, {}, role="internal_member")
                self.assertFalse(denied.get("ok"), tool_name)
                self.assertIn("权限", str(denied.get("error")), tool_name)
        mocked.assert_not_called()

        # 既有只读工具与页面路由映射不回归（本议题相关的 45 个既有工具中抽查代表性映射）
        self.assertEqual(perm.tool_action("list_prices"), "config.read")
        self.assertEqual(perm.tool_action("list_subscription_costs"), "usage.summary.read")
        self.assertEqual(perm.tool_action("tracking_status"), "config.read")
        self.assertEqual(perm.tool_action("list_change_proposals"), "config.read")
        self.assertEqual(perm.classify_route("GET", "/api/prices"), ("action", "config.read"))
        self.assertEqual(perm.classify_route("GET", "/api/costs/allocation"), ("action", "usage.summary.read"))
        self.assertEqual(perm.classify_route("GET", "/api/tracking/overview"), ("action", "config.read"))
        readonly_tools = {item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")}
        for tool_name in AC_TOOL_ACTIONS:
            self.assertIn(tool_name, readonly_tools)
        for tool_name in AC_TOOL_ACTIONS:
            self.assertNotIn(tool_name, {item["function"]["name"] for item in chat_routes._tool_schemas("internal_member")})


if __name__ == "__main__":
    unittest.main()
