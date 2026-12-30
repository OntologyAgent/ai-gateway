"""议题 #353：已有接入方模型管理与线路移除的数据语义、历史归属与变更自动重载。

覆盖设计「删除的数据语义与历史归属」「变更应用与重载提示」两节的可自动化部分：
- 停用线路后用量日汇总仍按 endpoint_id 分组并保留原模型/服务商归属，不依赖登记库 endpoints 表；
- 订阅成本分摊仍按停用线路的 endpoints 行反查接入方，历史事件继续归属原接入方；
- 变更应用对入口类操作按计划 reload_required 自动重载并写重载审计；endpoint.delete 不是合法操作。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.pricing import service as pricing
from server.subscriptions import service as subscription_service
from server.subscriptions import templates as subscription_templates
from server.usage import summary as usage_summary

PASSWORD = "StrongPassw0rd!"

USAGE_DAILY_SCHEMA = """CREATE TABLE usage_daily (
    day TEXT NOT NULL,
    org_id TEXT NOT NULL,
    org_kind TEXT NOT NULL,
    project_id TEXT NOT NULL,
    application_id TEXT NOT NULL,
    virtual_key_id TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint_id TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    rejected INTEGER NOT NULL,
    tokens_in INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL,
    not_captured INTEGER NOT NULL,
    last_ts TEXT NOT NULL,
    PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
)"""


def _make_registry(path: str, *, endpoint_enabled: int) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INT, type TEXT);"
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,"
        " upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INT, enabled INT);"
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
    )
    conn.execute(
        "INSERT INTO providers VALUES ('zhipu-coding','智谱 Coding Plan','ZHIPU_CODING_API_KEY',1,'zhipu-coding')"
    )
    conn.execute(
        "INSERT INTO endpoints VALUES ('e-disabled','zhipu-coding','glm-5.4','openai_chat','glm-5.4',"
        "'https://open.bigmodel.cn/api/coding/paas/v4','chat',100,?)",
        (endpoint_enabled,),
    )
    conn.commit()
    conn.close()


def _make_usage_events(path: str, rows: list[tuple]) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE usage_events (request_id TEXT PRIMARY KEY, ts TEXT, tenant_id TEXT, virtual_key_id TEXT,"
        " subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, project_source TEXT,"
        " application_id TEXT, application_source TEXT, tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT,"
        " endpoint_id TEXT, status_code INT, tokens_in INT, tokens_out INT, cached_tokens INT, usage_state TEXT,"
        " latency_ms INT, ttft_ms INT);"
    )
    conn.executemany("INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _event(request_id: str, ts: str, model: str, endpoint_id: str, tokens_in: int, tokens_out: int) -> tuple:
    return (
        request_id, ts, "t1", "vk1", "person", "u1", "org1", "internal", "proj1", "key",
        "", "", "", "", "open.bigmodel.cn", model, endpoint_id, 200, tokens_in, tokens_out, 0,
        "captured", 100, None,
    )


class UsageHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.usage = str(Path(self.tmp.name) / "usage.db")
        conn = sqlite3.connect(self.usage)
        conn.execute(USAGE_DAILY_SCHEMA)
        conn.executemany(
            "INSERT INTO usage_daily VALUES (" + ",".join("?" * 18) + ")",
            [
                (
                    "2026-12-15", "org1", "internal", "p1", "app1", "vk1", "glm-5.4", "zhipu-coding",
                    "e-disabled", 200, 5, 0, 0, 500, 100, 0, 0, "2026-12-15T09:00:00Z",
                ),
                (
                    "2026-12-15", "org1", "internal", "p1", "app1", "vk1", "glm-5.4", "zhipu-coding",
                    "e-disabled", 500, 1, 1, 0, 20, 0, 0, 0, "2026-12-15T10:00:00Z",
                ),
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_usage_summary_keeps_endpoint_attribution_after_endpoint_disable(self):
        # 线路停用或被移除后，登记库 endpoints 行不存在也不影响用量库按 endpoint_id 独立分组。
        out = usage_summary.summary(self.usage, window_days=1, today=date(2026, 12, 15))
        self.assertEqual(out["total"], 6)
        self.assertEqual(out["tokens_in"], 520)
        self.assertEqual(out["tokens_out"], 100)
        self.assertIn(
            {"endpoint_id": "e-disabled", "total": 6, "failed": 1},
            out["by_endpoint"],
            "停用线路的历史用量仍按原 endpoint_id 归属",
        )
        by_model = usage_summary.aggregate(
            self.usage, window_days=1, group_by="model", today=date(2026, 12, 15)
        )
        self.assertEqual([row["label"] for row in by_model["rows"]], ["glm-5.4"])
        self.assertEqual(by_model["totals"]["calls"], 6)
        by_provider = usage_summary.aggregate(
            self.usage, window_days=1, group_by="provider", today=date(2026, 12, 15)
        )
        self.assertEqual([row["label"] for row in by_provider["rows"]], ["zhipu-coding"])
        self.assertEqual(by_provider["totals"]["calls"], 6)


class SubscriptionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = str(root / "admin.db")
        self.registry = str(root / "reg.db")
        self.usage = str(root / "usage.db")
        AuthStore(self.admin).initialize()
        _make_registry(self.registry, endpoint_enabled=0)
        _make_usage_events(self.usage, [
            _event("r1", "2026-12-10T03:00:00Z", "glm-5.4", "e-disabled", 1000, 200),
        ])
        catalog = subscription_templates.load_template_catalog()
        self.template = subscription_templates.match_templates(
            catalog, preset_id="zhipu-coding", model="glm-5.4"
        )[0]

    def tearDown(self):
        self.tmp.cleanup()

    def _apply_price_ops(self, ops: list[dict], change_id: str) -> None:
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": ops}
        code, report, _ = pricing.plan_price_change(ops, change_id, self.admin, self.registry)
        self.assertEqual(code, 0, report)
        code, report, _ = pricing.apply_price_change(doc, self.admin, self.registry)
        self.assertEqual(code, 0, report)

    def _seed_subscription(self) -> None:
        tpl = self.template
        self._apply_price_ops([{
            "op": "billing_plan.publish", "id": tpl["plan_id"], "provider_id": "zhipu-coding",
            "product_line": tpl["product_line"], "name": tpl["name"], "tier": tpl["tier"],
            "currency": tpl["currency"], "effective_from": "2026-12-01T00:00:00Z",
            "price_json": tpl["price_json"], "quotas_json": tpl["quotas_json"],
            "credit_charge_json": tpl["credit_charge_json"], "rate_limits_json": tpl["rate_limits_json"],
            "overage_json": tpl["overage_json"], "eligibility_json": tpl["eligibility_json"], "note": tpl["note"],
        }], "c-plan-353")
        self._apply_price_ops([{
            "op": "billing_plan_holding.upsert", "id": "sub-glm-lite", "provider_id": "zhipu-coding",
            "plan_id": tpl["plan_id"], "plan_version": 1, "provider_account_ref": "acct-1",
            "starts_at": "2026-12-01T00:00:00Z", "ends_at": None,
            "paid_amount_micros": tpl["price_json"]["price_micros"], "auto_renew": True,
            "status": "active", "note": "",
        }], "c-hold-353")
        binding_ops = [{
            "op": "subscription_binding.upsert", "holding_id": "sub-glm-lite",
            "scope_kind": "endpoint_id", "scope_value": "e-disabled",
        }]
        code, report, _ = subscription_service.plan_change(binding_ops, "c-bind-353", self.admin, self.registry)
        self.assertEqual(code, 0, report)
        doc = {"change_id": "c-bind-353", "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": binding_ops}
        code, report, _ = subscription_service.apply_change(doc, self.admin, self.registry, self.usage)
        self.assertEqual(code, 0, report)

    def test_subscription_allocation_resolves_provider_from_disabled_endpoint_row(self):
        self._seed_subscription()
        # 登记库 endpoints 里 e-disabled 的 enabled=0，但行仍保留；分摊按行反查 provider_id 仍指向原接入方。
        alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", None)
        self.assertEqual(len(alloc["lines"]), 1)
        line = alloc["lines"][0]
        self.assertEqual(line["provider_id"], "zhipu-coding", "停用线路的历史订阅用量仍归属原接入方")
        self.assertEqual(line["model"], "glm-5.4")
        self.assertEqual(line["tokens_total"], 1200)
        self.assertEqual(line["unallocated"], 0)
        self.assertEqual(alloc["summary"]["unrated"], [])


class ChangeApplyAutoReloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        acc, inv = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(inv["token"], PASSWORD)
        self.root_id = acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,"
            " virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER,"
            " failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,"
            " not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit()
        conn.close()

        self.ctx = {"account_id": self.root_id, "login_name": "root", "display_name": "Root",
                    "kind": "internal", "session_id": "sess-1"}
        self.reload_required = True
        self.run_admin_calls = []

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append((doc, plan_only))
            report = {
                "ok": True,
                "changes": [{"op": "endpoint.disable", "id": "e1"}],
                "reload_required": self.reload_required,
            }
            return 0, report, None, None

        self.reload_mock = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 1}
        )
        self.record_reload_mock = mock.AsyncMock()

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", new=self.reload_mock),
            mock.patch.object(main, "_record_reload", new=self.record_reload_mock),
            mock.patch.object(main, "_plans", {}),
        ]
        for p in self.patches:
            p.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    async def test_change_apply_with_endpoint_ops_auto_reloads_and_records_audit(self):
        ops = [{"op": "endpoint.disable", "id": "e1"}, {"op": "endpoint.disable", "id": "e2"}]
        plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "减少模型线路"})
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["reload_required"], "启用线路变化时计划报告需要重载")
        token = body["change_token"]
        self.assertTrue(token)
        self.assertEqual(self.run_admin_calls[-1][1], True)
        self.assertEqual(self.run_admin_calls[-1][0]["ops"], ops)

        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["reload"], {"called": True, "ok": True, "detail": None, "endpoint_count": 1})
        self.reload_mock.assert_awaited_once()
        self.record_reload_mock.assert_awaited_once()
        apply_doc = self.run_admin_calls[-1][0]
        self.assertEqual(self.run_admin_calls[-1][1], False)
        self.assertEqual(self.record_reload_mock.await_args.args[2], apply_doc["change_id"])
        self.assertEqual(self.record_reload_mock.await_args.kwargs["actor"], self.root_id)

        # 计划明确不需要重载时不调用自动重载。
        self.reload_required = False
        plan2 = await self.client.post("/api/change/plan", json={"ops": ops})
        self.assertEqual(plan2.status_code, 200, plan2.text)
        self.reload_mock.reset_mock()
        self.record_reload_mock.reset_mock()
        applied2 = await self.client.post("/api/change/apply", json={"change_token": plan2.json()["change_token"]})
        self.assertEqual(applied2.status_code, 200, applied2.text)
        self.assertEqual(applied2.json()["reload"], {"called": False, "ok": None, "detail": None})
        self.reload_mock.assert_not_awaited()
        self.record_reload_mock.assert_not_awaited()
