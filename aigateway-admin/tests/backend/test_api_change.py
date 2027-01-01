"""变更计划/应用路由单测（/api/change/plan 与 /api/change/apply 的关键分支）。"""

from __future__ import annotations

import sqlite3
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore

PASSWORD = "StrongPassw0rd!"


class ChangeRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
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
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit(); conn.close()

        self.ctx = {"account_id": self.root_id, "login_name": "root", "display_name": "Root",
                    "kind": "internal", "session_id": "sess-1"}
        self.plan_result = (0, {"ok": True, "changes": [{"op": "setting.upsert", "id": "usage.day_offset"}], "reload_required": True}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [], "reload_required": True}, None, None)
        self.run_admin_calls = []

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append((doc, plan_only))
            return self.plan_result if plan_only else self.apply_result

        async def fake_gateway_reload():
            return {"called": True, "ok": True, "detail": None}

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
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for p in self.patches:
            p.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    async def test_plan_and_apply_validation(self):
        bad_json = await self.client.post("/api/change/plan", content="not json")
        self.assertEqual(bad_json.status_code, 422)
        for ops in ([], "x", [{"op": "setting.upsert"}] * 51):
            response = await self.client.post("/api/change/plan", json={"ops": ops})
            self.assertEqual(response.status_code, 422, ops)
        unknown = await self.client.post("/api/change/plan", json={"ops": [{"op": "bogus.op"}]})
        self.assertEqual(unknown.status_code, 403)
        mixed_price = await self.client.post(
            "/api/change/plan", json={"ops": [{"op": "price.publish"}, {"op": "provider.upsert"}]}
        )
        self.assertEqual(mixed_price.status_code, 422)
        self.assertIn("价格类操作必须单独成文档", mixed_price.json()["detail"])
        mixed_quota = await self.client.post(
            "/api/change/plan", json={"ops": [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a"}]}
        )
        self.assertEqual(mixed_quota.status_code, 422)
        bad_proposal = await self.client.post(
            "/api/change/plan", json={"ops": [{"op": "setting.upsert"}], "proposal_id": "bad id!"}
        )
        self.assertEqual(bad_proposal.status_code, 422)
        self.assertEqual(bad_proposal.json()["error"], "invalid_proposal_id")

        future_expiry = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(main, "_gateway_sees_expiry", new=mock.AsyncMock(return_value=False)):
            expiry = await self.client.post(
                "/api/change/plan",
                json={"ops": [{"op": "key.create", "expires_at": future_expiry}]},
            )
        self.assertEqual(expiry.status_code, 422)
        self.assertEqual(expiry.json()["error"], "expiry_column_not_seen_by_gateway")

        unknown_apply = await self.client.post("/api/change/apply", json={"change_token": "nope"})
        self.assertEqual(unknown_apply.status_code, 422)
        self.assertEqual(unknown_apply.json()["error"], "change_token_invalid")
        main._plans["expired"] = {"doc": {"ops": [{"op": "setting.upsert"}], "change_id": "c1"},
                                  "expires_at": time.time() - 5, "used": False}
        expired = await self.client.post("/api/change/apply", json={"change_token": "expired"})
        self.assertEqual(expired.status_code, 422)
        self.assertEqual(expired.json()["error"], "change_token_expired")
        main._plans["used"] = {"doc": {"ops": [{"op": "setting.upsert"}], "change_id": "c2"},
                               "expires_at": time.time() + 60, "used": True}
        used = await self.client.post("/api/change/apply", json={"change_token": "used"})
        self.assertEqual(used.status_code, 422)
        self.assertEqual(used.json()["error"], "change_token_used")

    async def test_plan_failure_and_apply_success_with_reload(self):
        self.plan_result = (0, {"ok": True, "changes": [{"op": "setting.upsert"}], "reload_required": True}, None, None)
        plan = await self.client.post(
            "/api/change/plan", json={"ops": [{"op": "setting.upsert", "key": "usage.day_offset", "value": "UTC"}], "reason": "改时区"}
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        token = body["change_token"]
        self.assertTrue(token)
        self.assertEqual(token, body["change_token"])
        self.assertEqual(self.run_admin_calls[-1][1], True)
        self.assertEqual(self.run_admin_calls[-1][0]["actor"], self.root_id)
        self.assertIn(token, main._plans)
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertTrue(applied.json()["reload"]["ok"])
        self.assertNotIn(token, main._plans)
        main._record_reload.assert_awaited()
        self.assertEqual(main._record_reload.await_args.kwargs["actor"], self.root_id)
        replay = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(replay.status_code, 422)

        self.apply_result = (0, {"ok": True, "reload_required": True}, None, "agw-secret-once")
        plan2 = await self.client.post("/api/change/plan", json={"ops": [{"op": "setting.upsert"}]})
        token2 = plan2.json()["change_token"]
        applied2 = await self.client.post("/api/change/apply", json={"change_token": token2})
        self.assertEqual(applied2.status_code, 200, applied2.text)
        self.assertEqual(applied2.json()["secret"], "agw-secret-once")

        self.plan_result = (4, {"ok": False, "errors": ["库结构不匹配"], "write_blocked": True}, "exit 4", None)
        failed_plan = await self.client.post("/api/change/plan", json={"ops": [{"op": "setting.upsert"}]})
        self.assertEqual(failed_plan.status_code, 500)
        self.assertEqual(failed_plan.json()["error"], "plan_failed")
        self.assertTrue(failed_plan.json()["write_blocked"])

        self.plan_result = (2, None, "校验失败", None)
        rejected = await self.client.post("/api/change/plan", json={"ops": [{"op": "setting.upsert"}]})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(rejected.json()["error"], "change_document_rejected")

        self.plan_result = (0, {"ok": True, "changes": [{"op": "setting.upsert"}], "reload_required": False}, None, None)
        self.apply_result = (2, {"ok": False, "errors": ["冲突"]}, "冲突细节", None)
        plan3 = await self.client.post("/api/change/plan", json={"ops": [{"op": "setting.upsert"}]})
        token3 = plan3.json()["change_token"]
        failed_apply = await self.client.post("/api/change/apply", json={"change_token": token3})
        self.assertEqual(failed_apply.status_code, 422)
        self.assertEqual(failed_apply.json()["exit_code"], 2)
        self.assertIn(token3, main._plans)

    async def test_apply_reload_failure_keeps_reload_shape_and_reports_reason(self):
        reason = (
            "这次重载会把启用接入点从 2 个变成 0 个，所有模型请求会退到单上游兜底。"
            "需在请求里带 confirm_empty_endpoints=true 确认，网关仍在用旧快照。"
        )

        async def blocked_reload():
            return {"called": True, "ok": False, "detail": reason}

        self.plan_result = (0, {"ok": True, "changes": [{"op": "setting.upsert"}], "reload_required": True}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [], "reload_required": True}, None, None)
        with mock.patch.object(main, "_gateway_reload", side_effect=blocked_reload):
            plan = await self.client.post(
                "/api/change/plan", json={"ops": [{"op": "setting.upsert"}], "reason": "清空启用接入点"}
            )
            self.assertEqual(plan.status_code, 200, plan.text)
            token = plan.json()["change_token"]
            applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(body["reload"], {"called": True, "ok": False, "detail": reason})
        main._record_reload.assert_awaited()
        self.assertEqual(
            main._record_reload.await_args.args[1],
            {"called": True, "ok": False, "detail": reason},
        )
        self.assertEqual(main._record_reload.await_args.kwargs["actor"], self.root_id)

    async def test_sensitive_apply_requires_reauth(self):
        main._plans["t-key"] = {
            "doc": {"change_id": "c-key", "ops": [{"op": "key.create", "subject_id": "sub-1"}]},
            "expires_at": time.time() + 60,
            "used": False,
        }
        missing = await self.client.post("/api/change/apply", json={"change_token": "t-key"})
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["ops"], ["key.create"])

        bad = await self.client.post(
            "/api/change/apply", json={"change_token": "t-key"}, headers={"X-Reauth-Token": "bad"}
        )
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(bad.json()["error"], "reauth_invalid")

        issued = self.store.issue_reauth_token(
            self.root_id, self.ctx["session_id"], main.REAUTH_SCOPE, main._change_context("t-key"), main.REAUTH_TTL_SECONDS
        )
        ok = await self.client.post(
            "/api/change/apply", json={"change_token": "t-key"}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        reused = await self.client.post(
            "/api/change/apply", json={"change_token": "t-key"}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(reused.status_code, 422)

    async def test_price_document_dispatch(self):
        with mock.patch.object(main.pricing_service, "has_price_ops", return_value=True), \
             mock.patch.object(main.pricing_service, "is_price_only_ops", return_value=True), \
             mock.patch.object(main.pricing_service, "plan_price_change", return_value=(0, {"ok": True, "changes": [{"op": "price.publish", "id": "deepseek-v4"}], "reload_required": False}, None)) as plan_price, \
             mock.patch.object(main.pricing_service, "apply_price_change", return_value=(0, {"ok": True, "reload_required": False}, None)) as apply_price:
            plan = await self.client.post("/api/change/plan", json={"ops": [{"op": "price.publish"}]})
            self.assertEqual(plan.status_code, 200, plan.text)
            plan_price.assert_called_once()
            token = plan.json()["change_token"]
            proof = self.store.issue_reauth_token(
                self.root_id, self.ctx["session_id"], main.REAUTH_SCOPE, main._change_context(token), main.REAUTH_TTL_SECONDS
            )
            applied = await self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": proof["token"]}
            )
            self.assertEqual(applied.status_code, 200, applied.text)
            apply_price.assert_called_once()
        with mock.patch.object(main.subscription_service, "has_subscription_ops", return_value=True), \
             mock.patch.object(main.subscription_service, "is_subscription_only_ops", return_value=True), \
             mock.patch.object(main.subscription_service, "plan_change", return_value=(0, {"ok": True, "changes": [{"op": "subscription_cost.record", "id": "2026-12"}], "reload_required": False}, None)), \
             mock.patch.object(main.subscription_service, "apply_change", return_value=(0, {"ok": True, "reload_required": False}, None)) as apply_sub:
            plan = await self.client.post("/api/change/plan", json={"ops": [{"op": "subscription_cost.record"}]})
            self.assertEqual(plan.status_code, 200, plan.text)
            token = plan.json()["change_token"]
            proof = self.store.issue_reauth_token(
                self.root_id, self.ctx["session_id"], main.REAUTH_SCOPE, main._change_context(token), main.REAUTH_TTL_SECONDS
            )
            applied = await self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": proof["token"]}
            )
            self.assertEqual(applied.status_code, 200, applied.text)
            apply_sub.assert_called_once()
