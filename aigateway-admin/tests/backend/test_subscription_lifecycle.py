"""订阅生命周期检查（自动续期 / 失效停用）测试。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from server.auth.store import AuthStore
from server.auth.permissions import classify_route
from server.pricing import billing_plans, service as pricing
from server.subscriptions import lifecycle
from server.subscriptions import service as subscription_service
from server.subscriptions import templates as subscription_templates


def _dt(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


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


class LifecyclePureTests(unittest.TestCase):
    def test_term_months_from_dates_and_price(self):
        self.assertEqual(lifecycle.holding_term_months({
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2027-01-01T00:00:00Z",
        }), 1)
        self.assertEqual(lifecycle.holding_term_months({
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2027-03-01T00:00:00Z",
        }), 3)
        self.assertEqual(lifecycle.holding_term_months({
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2027-12-01T00:00:00Z",
        }), 12)
        self.assertEqual(lifecycle.holding_term_months({
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2027-01-15T00:00:00Z",
            "paid_amount_micros": 1908000000,
            "price_json": {"price_micros": 199000000, "term_prices": {"year": 1908000000}},
        }), 12)
        self.assertEqual(lifecycle.holding_term_months({"starts_at": "bad"}), 1)
        # 已续过多次：靠起止跨度与金额倍数推断原周期
        month_price = 199000000
        year_price = 1908000000
        self.assertEqual(lifecycle.holding_term_months({
            "starts_at": "2026-11-20T00:00:00Z", "ends_at": "2027-01-20T00:00:00Z",
            "paid_amount_micros": month_price * 2,
            "price_json": {"price_micros": month_price, "term_prices": {"year": year_price}},
        }), 1)
        self.assertEqual(lifecycle.holding_term_months({
            "starts_at": "2026-01-01T00:00:00Z", "ends_at": "2028-01-01T00:00:00Z",
            "paid_amount_micros": year_price * 2,
            "price_json": {"price_micros": month_price, "term_prices": {"year": year_price}},
        }), 12)
        self.assertEqual(lifecycle.holding_term_amount({
            "starts_at": "2026-11-20T00:00:00Z", "ends_at": "2027-01-20T00:00:00Z",
            "paid_amount_micros": month_price * 2,
            "price_json": {"price_micros": month_price},
        }, 1), month_price)

    def test_renew_ends_at_rolls_forward_across_missed_cycles(self):
        now = _dt("2026-12-23T00:00:00Z")
        self.assertEqual(lifecycle.renew_ends_at("2026-12-20T00:00:00Z", 1, now), "2027-01-20T00:00:00Z")
        self.assertEqual(lifecycle.renew_ends_at("2026-12-20T00:00:00Z", 12, now), "2027-12-20T00:00:00Z")
        # 已经错过两个周期也要顺延到未来
        self.assertEqual(lifecycle.renew_ends_at("2026-10-20T00:00:00Z", 1, now), "2027-01-20T00:00:00Z")
        self.assertEqual(lifecycle.renew_ends_at("2027-06-01T00:00:00Z", 1, now), "2027-06-01T00:00:00Z")
        self.assertIsNone(lifecycle.renew_ends_at("bad", 1, now))

    def test_classify_balance_result(self):
        self.assertEqual(lifecycle.classify_balance_result({
            "status": "ok", "ok": True, "quota": {"pools": [{"id": "tokens_5h"}]},
        })[0], "active")
        self.assertEqual(lifecycle.classify_balance_result({
            "status": "unsupported", "reason": "no_active_plan",
        }), ("inactive", "no_active_plan"))
        self.assertEqual(lifecycle.classify_balance_result({
            "status": "error", "error": "balance_http_error", "upstream_status": 401,
        })[0], "inactive")
        self.assertEqual(lifecycle.classify_balance_result({
            "status": "error", "error": "balance_http_error", "upstream_status": 500,
        })[0], "unknown")
        self.assertEqual(lifecycle.classify_balance_result({
            "status": "ok", "ok": True, "quota": {"pools": []}, "balance": {"items": []},
        })[0], "unknown")
        self.assertEqual(lifecycle.classify_balance_result({"status": "unsupported", "reason": "requires_admin_key"})[0], "unknown")
        self.assertEqual(lifecycle.classify_balance_result(None)[0], "unknown")

    def test_disable_ops_provider_and_endpoints(self):
        providers = {"zhipu-coding": {"enabled": True}, "other": {"enabled": True}}
        endpoints = {
            "e-54": {"provider_id": "zhipu-coding", "enabled": True},
            "e-flash": {"provider_id": "zhipu-coding", "enabled": True},
            "e-other": {"provider_id": "other", "enabled": True},
        }
        bindings = [{"scope_kind": "provider_id", "scope_value": "zhipu-coding"}]
        ops = lifecycle.disable_ops_for_holding(bindings, providers, endpoints)
        self.assertEqual(ops, [
            {"op": "provider.disable", "id": "zhipu-coding"},
            {"op": "endpoint.disable", "id": "e-54"},
            {"op": "endpoint.disable", "id": "e-flash"},
        ])
        # 绑定线路只停对应线路；已停用的不重复写
        endpoints["e-54"]["enabled"] = False
        ops = lifecycle.disable_ops_for_holding(
            [{"scope_kind": "endpoint_id", "scope_value": "e-54"}, {"scope_kind": "endpoint_id", "scope_value": "e-flash"}],
            providers, endpoints,
        )
        self.assertEqual(ops, [{"op": "endpoint.disable", "id": "e-flash"}])

    def test_holding_effective_state_invalid(self):
        self.assertEqual(billing_plans.holding_effective_state(
            {"status": "invalid", "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2027-01-01T00:00:00Z"},
            "2026-12-15T00:00:00Z",
        ), "invalid")
        self.assertEqual(classify_route("POST", "/api/subscriptions/lifecycle/run"), ("action", "price.write"))

    def test_env_parsing(self):
        self.assertFalse(lifecycle.enabled_from_env({}))
        self.assertTrue(lifecycle.enabled_from_env({"SUBSCRIPTION_LIFECYCLE_ENABLED": "1"}))
        self.assertEqual(lifecycle.daily_at_from_env({}), "04:15")
        self.assertEqual(lifecycle.daily_at_from_env({"SUBSCRIPTION_LIFECYCLE_DAILY_AT": "05:20"}), "05:20")
        self.assertEqual(lifecycle.renew_before_hours_from_env({}), 24)
        self.assertEqual(lifecycle.renew_before_hours_from_env({"SUBSCRIPTION_RENEW_BEFORE_HOURS": "72"}), 72)
        self.assertEqual(lifecycle.renew_before_hours_from_env({"SUBSCRIPTION_RENEW_BEFORE_HOURS": "bad"}), 24)


class LifecycleRunTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.admin = str(self.dir / "admin.db")
        self.registry = str(self.dir / "reg.db")
        AuthStore(self.admin).initialize()
        lifecycle.reset_inactive_streaks()
        _make_registry(self.registry)
        self.template = subscription_templates.match_templates(
            subscription_templates.load_template_catalog(), preset_id="zhipu-coding", model="glm-5.4"
        )[0]
        self._seed_plan_and_holding()

    def tearDown(self):
        self.tmp.cleanup()

    def _apply(self, ops: list[dict], change_id: str):
        if ops and ops[0]["op"].startswith("subscription_binding."):
            doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": ops}
            code, report, _ = subscription_service.apply_change(doc, self.admin, self.registry)
            self.assertEqual(code, 0, report)
            return
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": ops}
        code, report, _ = pricing.plan_price_change(ops, change_id, self.admin, self.registry)
        self.assertEqual(code, 0, report)
        code, report, _ = pricing.apply_price_change(doc, self.admin, self.registry)
        self.assertEqual(code, 0, report)

    def _seed_plan_and_holding(self, *, ends_at: str = "2026-12-20T00:00:00Z", auto_renew: bool = True):
        tpl = self.template
        plan_op = {
            "op": "billing_plan.publish", "id": tpl["plan_id"], "provider_id": "zhipu-coding",
            "product_line": tpl["product_line"], "name": tpl["name"], "tier": tpl["tier"],
            "currency": tpl["currency"], "effective_from": "2026-12-01T00:00:00Z",
            "price_json": tpl["price_json"], "quotas_json": tpl["quotas_json"],
            "credit_charge_json": tpl["credit_charge_json"], "rate_limits_json": tpl["rate_limits_json"],
            "overage_json": tpl["overage_json"], "eligibility_json": tpl["eligibility_json"], "note": tpl["note"],
        }
        self._apply([plan_op], "c-plan")
        holding_op = {
            "op": "billing_plan_holding.upsert", "id": "sub-glm-life", "provider_id": "zhipu-coding",
            "plan_id": tpl["plan_id"], "plan_version": 1, "provider_account_ref": "acct-1",
            "starts_at": "2026-11-20T00:00:00Z", "ends_at": ends_at,
            "paid_amount_micros": tpl["price_json"]["price_micros"], "auto_renew": auto_renew,
            "status": "active", "note": "",
        }
        self._apply([holding_op], "c-hold")
        self._apply([
            {"op": "subscription_binding.upsert", "holding_id": "sub-glm-life", "scope_kind": "provider_id", "scope_value": "zhipu-coding"}
        ], "c-bind")

    def _balance(self, item: dict) -> dict:
        return {"zhipu-coding": item}

    async def test_active_auto_renew_extends_end_date_and_audits(self):
        now = _dt("2026-12-23T00:00:00Z")
        applied: list[dict] = []

        async def apply_holding(holding, **kwargs):
            applied.append({"holding": holding, "kwargs": kwargs})
            change_id = lifecycle._change_id("sub-lifecycle", holding["id"], holding.get("ends_at"), kwargs["ends_at"], kwargs["status"])
            doc = {
                "change_id": change_id, "actor": "system:subscription-lifecycle",
                "reason": kwargs["reason"], "source_ip": "system",
                "ops": [lifecycle._holding_op(holding, ends_at=kwargs["ends_at"], status=kwargs["status"])],
            }
            code, report, detail = pricing.apply_price_change(doc, self.admin, self.registry)
            return {"ok": code == 0 and bool(report and report.get("ok")), "change_id": change_id, "detail": detail}

        result = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "ok", "ok": True, "quota": {"pools": [{"id": "tokens_5h"}]}}),
            apply_holding=apply_holding,
            actor="acct-manual",
            source_ip="10.0.0.9",
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(applied[0]["kwargs"]["actor"], "acct-manual")
        self.assertEqual(applied[0]["kwargs"]["source_ip"], "10.0.0.9")
        self.assertEqual((result["checked"], result["renewed"], result["invalidated"], result["failed"]), (1, 1, 0, 0), result)
        self.assertEqual(result["actions"][0]["action"], "renewed")
        self.assertEqual(result["actions"][0]["to"], "2027-01-20T00:00:00Z")
        row = subscription_service.get_subscription(self.admin, self.registry, "sub-glm-life", now=now.timestamp())
        assert row is not None
        self.assertEqual(row["ends_at"], "2027-01-20T00:00:00Z")
        self.assertEqual(row["effective_state"], "active")
        changes = pricing.pricing_changes(self.admin, 10)
        self.assertTrue(any(item.get("actor") == "system:subscription-lifecycle" for item in changes))

    async def test_no_active_plan_invalidates_and_disables_lines(self):
        now = _dt("2026-12-23T00:00:00Z")
        disabled: list[dict] = []

        async def disable_lines(holding, **kwargs):
            disabled.append(holding)
            return {"ok": True, "ops_count": 3, "reload_ok": True}

        result = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "unsupported", "reason": "no_active_plan"}),
            disable_lines=disable_lines,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["invalidated"], result["renewed"], result["failed"]), (1, 0, 0), result)
        self.assertEqual(result["actions"][0]["action"], "invalidated")
        self.assertEqual(len(disabled), 1)
        row = subscription_service.get_subscription(self.admin, self.registry, "sub-glm-life", now=now.timestamp())
        assert row is not None
        self.assertEqual(row["status"], "invalid")
        self.assertEqual(row["effective_state"], "invalid")
        # 下一轮不再重复处理
        result2 = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "unsupported", "reason": "no_active_plan"}),
            disable_lines=disable_lines,
        )
        self.assertEqual((result2["checked"], result2["invalidated"]), (0, 0), result2)

    async def test_upstream_401_403_needs_consecutive_confirmation(self):
        now = _dt("2026-12-23T00:00:00Z")
        disabled: list[dict] = []

        async def disable_lines(holding, **kwargs):
            disabled.append(holding)
            return {"ok": True, "ops_count": 3, "reload_ok": True}

        transient = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "error", "error": "balance_timeout"}),
            disable_lines=disable_lines,
        )
        self.assertEqual((transient["invalidated"], transient["skipped"], len(disabled)), (0, 1, 0), transient)
        rejected = self._balance({"status": "error", "error": "balance_http_error", "upstream_status": 403})
        for attempt in (1, 2):
            pending = await lifecycle.run_once(
                self.admin, self.registry, now=now,
                query_balances=lambda ids: rejected,
                disable_lines=disable_lines,
            )
            self.assertEqual((pending["invalidated"], pending["skipped"], len(disabled)), (0, 1, 0), pending)
            self.assertIn(f"confirm_{attempt}/3", pending["actions"][0]["reason"])
        # 中途恢复有效套餐必须清零连续计数
        recovered = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "ok", "ok": True, "quota": {"pools": [{"id": "tokens_5h"}]}}),
            disable_lines=disable_lines,
        )
        self.assertEqual(recovered["checked"], 1)
        reset_probe = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: rejected,
            disable_lines=disable_lines,
        )
        self.assertIn("confirm_1/3", reset_probe["actions"][0]["reason"])
        await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: rejected,
            disable_lines=disable_lines,
        )
        confirmed = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: rejected,
            disable_lines=disable_lines,
        )
        self.assertEqual((confirmed["invalidated"], len(disabled)), (1, 1), confirmed)

    async def test_upstream_401_and_403_interleaved_count_as_one_streak(self):
        now = _dt("2026-12-23T00:00:00Z")
        disabled: list[dict] = []

        async def disable_lines(holding, **kwargs):
            disabled.append(holding)
            return {"ok": True, "ops_count": 3, "reload_ok": True}

        responses = [
            self._balance({"status": "error", "error": "balance_http_error", "upstream_status": 401}),
            self._balance({"status": "error", "error": "balance_http_error", "upstream_status": 403}),
            self._balance({"status": "error", "error": "balance_http_error", "upstream_status": 401}),
        ]
        lifecycle.reset_inactive_streaks()
        for attempt, payload in enumerate(responses, start=1):
            result = await lifecycle.run_once(
                self.admin, self.registry, now=now,
                query_balances=lambda ids, payload=payload: payload,
                disable_lines=disable_lines,
            )
            self.assertEqual(result["checked"], 1)
            if attempt < 3:
                self.assertEqual((result["invalidated"], result["skipped"], len(disabled)), (0, 1, 0), result)
                self.assertIn(f"confirm_{attempt}/3", result["actions"][0]["reason"])
            else:
                self.assertEqual((result["invalidated"], len(disabled)), (1, 1), result)

    async def test_disable_failure_keeps_status_active_for_retry(self):
        now = _dt("2026-12-23T00:00:00Z")

        async def disable_lines(holding, **kwargs):
            return {"ok": False, "ops_count": 3, "reload_ok": False, "detail": "gateway_unreachable"}

        result = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "unsupported", "reason": "no_active_plan"}),
            disable_lines=disable_lines,
        )
        self.assertEqual((result["invalidated"], result["failed"]), (0, 1), result)
        row = subscription_service.get_subscription(self.admin, self.registry, "sub-glm-life", now=now.timestamp())
        assert row is not None
        self.assertEqual(row["status"], "active")

    async def test_disable_reload_failure_retries_reload_before_invalidating(self):
        from server import main

        reloads = 0
        records: list[tuple] = []

        async def run_admin(doc, plan_only):
            conn = sqlite3.connect(self.registry)
            conn.execute("UPDATE providers SET enabled = 0 WHERE id = 'zhipu-coding'")
            conn.execute("UPDATE endpoints SET enabled = 0 WHERE provider_id = 'zhipu-coding'")
            conn.commit()
            conn.close()
            return 0, {"ok": True, "reload_required": True}, "", None

        async def reload_gateway():
            nonlocal reloads
            reloads += 1
            ok = reloads >= 2
            return {"called": True, "ok": ok, "detail": None if ok else "gateway_unreachable"}

        async def record_reload(ip, info, follow_up, actor="admin"):
            records.append((ip, info, follow_up, actor))

        holding = subscription_service.get_subscription(
            self.admin, self.registry, "sub-glm-life", now=_dt("2026-12-23T00:00:00Z").timestamp()
        )
        assert holding is not None
        with (
            mock.patch.object(main, "_run_admin", new=run_admin),
            mock.patch.object(main, "_gateway_reload", new=reload_gateway),
            mock.patch.object(main, "_record_reload", new=record_reload),
        ):
            first = await lifecycle._default_disable_lines(holding, admin_db=self.admin, registry_db=self.registry)
            second = await lifecycle._default_disable_lines(holding, admin_db=self.admin, registry_db=self.registry)
        self.assertFalse(first["ok"])
        self.assertEqual((first["ops_count"], first["reload_ok"]), (3, False))
        # 登记库已经停用，但上一轮重载失败：下一轮必须补重载，不能直接当作停用完成
        self.assertTrue(second["ok"], second)
        self.assertEqual((second["ops_count"], second["reload_ok"]), (0, True))
        self.assertEqual(reloads, 2)
        self.assertEqual(len(records), 2)
        self.assertEqual([item[3] for item in records], ["system:subscription-lifecycle"] * 2)

    async def test_registry_unavailable_skips_cycle_without_changes(self):
        now = _dt("2026-12-23T00:00:00Z")
        queried: list[list[str]] = []

        def query(ids):
            queried.append(list(ids))
            return self._balance({"status": "unsupported", "reason": "no_active_plan"})

        result = await lifecycle.run_once(
            self.admin, self.registry + ".missing", now=now,
            query_balances=query,
        )
        self.assertFalse(result["ok"])
        self.assertEqual((result["status"], result["detail"], result["checked"]), ("failed", "registry_unavailable", 0))
        self.assertEqual(queried, [])
        row = subscription_service.get_subscription(self.admin, self.registry, "sub-glm-life", now=now.timestamp())
        assert row is not None
        self.assertEqual(row["status"], "active")

    async def test_org_bound_and_unbound_subscription_still_renews(self):
        now = _dt("2026-12-23T00:00:00Z")
        self._apply([
            {"op": "subscription_binding.remove", "holding_id": "sub-glm-life", "scope_kind": "provider_id", "scope_value": "zhipu-coding"},
            {"op": "subscription_binding.upsert", "holding_id": "sub-glm-life", "scope_kind": "org", "scope_value": "org-1"},
        ], "c-org-bind")
        seen: list[list[str]] = []

        def query(ids):
            seen.append(list(ids))
            return self._balance({"status": "ok", "ok": True, "quota": {"pools": [{"id": "tokens_5h"}]}})

        before = subscription_service.get_subscription(
            self.admin, self.registry, "sub-glm-life", now=now.timestamp()
        )
        assert before is not None
        result = await lifecycle.run_once(self.admin, self.registry, now=now, query_balances=query)
        self.assertEqual((result["checked"], result["renewed"], result["failed"]), (1, 1, 0), result)
        self.assertEqual(seen, [["zhipu-coding"]])
        self.assertEqual(result["actions"][0]["paid_amount_micros"], before["paid_amount_micros"] * 2)
        row = subscription_service.get_subscription(self.admin, self.registry, "sub-glm-life", now=now.timestamp())
        assert row is not None
        self.assertEqual(row["ends_at"], "2027-01-20T00:00:00Z")
        self.assertEqual(row["paid_amount_micros"], before["paid_amount_micros"] * 2)

    async def test_auto_renew_false_and_not_due_are_skipped(self):
        now = _dt("2026-12-23T00:00:00Z")
        # 尚未到续期窗口：把结束日期推到 2 月
        conn = sqlite3.connect(self.admin)
        conn.execute("UPDATE billing_plan_holdings SET ends_at = '2027-02-01T00:00:00Z' WHERE id = 'sub-glm-life'")
        conn.commit()
        conn.close()
        result = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "ok", "ok": True, "quota": {"pools": [{"id": "tokens_5h"}]}}),
        )
        self.assertEqual((result["renewed"], result["skipped"]), (0, 1), result)
        self.assertEqual(result["actions"][0]["reason"], "not_due")
        # 关掉自动续费并让订阅过期
        conn = sqlite3.connect(self.admin)
        conn.execute("UPDATE billing_plan_holdings SET ends_at = '2026-12-20T00:00:00Z', auto_renew = 0 WHERE id = 'sub-glm-life'")
        conn.commit()
        conn.close()
        result2 = await lifecycle.run_once(
            self.admin, self.registry, now=now,
            query_balances=lambda ids: self._balance({"status": "ok", "ok": True, "quota": {"pools": [{"id": "tokens_5h"}]}}),
        )
        self.assertEqual((result2["renewed"], result2["skipped"]), (0, 1), result2)
        self.assertEqual(result2["actions"][0]["reason"], "auto_renew_disabled")

    async def test_scheduler_enabled_flag_and_start_stop(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(await lifecycle.start_subscription_lifecycle_scheduler(interval_seconds=0.01))
        with mock.patch.dict(os.environ, {"SUBSCRIPTION_LIFECYCLE_ENABLED": "1", "SUBSCRIPTION_LIFECYCLE_DAILY_AT": "04:15"}, clear=True):
            self.assertTrue(await lifecycle.start_subscription_lifecycle_scheduler(interval_seconds=0.01))
            self.assertFalse(await lifecycle.start_subscription_lifecycle_scheduler(interval_seconds=0.01))
            from server import main
            await main.stop_subscription_lifecycle_scheduler()


if __name__ == "__main__":
    unittest.main()
