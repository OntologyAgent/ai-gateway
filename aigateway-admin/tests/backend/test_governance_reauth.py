"""治理写操作二次验证（#240）单测：订阅绑定增删、配额增删、模型组发布/修改接入统一敏感操作二次验证。

覆盖 AC-1（治理写操作必须完成当前密码二次验证：未填/错密码拒绝且零变化，正确密码成功，凭据不泄露）
与 AC-2（页面、ChatUI 与直接调用 /api/change/plan + /api/change/apply 执行同一规则、权限先于二次验证）。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter

PASSWORD = "StrongPassw0rd!"
WRONG_PASSWORD = "StrongPassw0rd!-wrong"

EXISTING_SENSITIVE_OPS = (
    "key.create", "key.revoke", "key.set_expiry", "key.block", "key.unblock", "key.delete",
    "org.delete", "user.delete", "team.delete", "project.delete", "provider.set_secret",
    "price.publish", "price_rule.publish", "provider_fee.publish", "credit_pack.publish",
    "credit_ledger.append", "billing_plan.publish", "billing_plan_holding.upsert",
    "model_alias.upsert", "endpoint_price_binding.upsert", "endpoint_price_binding.remove",
    "subscription_cost.record",
)
GOVERNANCE_OPS = (
    ("subscription_binding.upsert", {
        "op": "subscription_binding.upsert", "holding_id": "sub-1",
        "scope_kind": "provider_id", "scope_value": "deepseek",
    }),
    ("subscription_binding.remove", {
        "op": "subscription_binding.remove", "holding_id": "sub-1",
        "scope_kind": "provider_id", "scope_value": "deepseek",
    }),
    ("quota.upsert", {
        "op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a",
        "period": "month", "max_requests": 10,
    }),
    ("quota.remove", {"op": "quota.remove", "scope_kind": "org", "scope_id": "org-a"}),
    ("model_group.upsert", {
        "op": "model_group.upsert", "id": "m-alpha",
        "visibility_mode": "selected", "visible_orgs": ["org-a"],
    }),
)


class GovernanceReauthTests(unittest.IsolatedAsyncioTestCase):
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
        root_acc, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        cost_acc, cost_invite = self.store.create_account("cost", "internal", "Cost", created_by=self.root_id)
        self.store.accept_invite(cost_invite["token"], PASSWORD)
        self.cost_id = cost_acc["id"]
        self.perm.set_role(self.cost_id, "cost_admin", updated_by="test")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT, priority INTEGER, enabled INTEGER);"
            "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT, sort_order INTEGER);"
            "CREATE TABLE model_group_visibility (model_group_id TEXT, org_id TEXT);"
            "CREATE TABLE quota_policies (id TEXT PRIMARY KEY, scope_kind TEXT, scope_id TEXT, period TEXT, max_requests INTEGER, max_tokens INTEGER, max_amount_micros INTEGER, max_concurrency INTEGER, rpm INTEGER, tpm INTEGER);"
            "INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 1);"
            "INSERT INTO endpoints VALUES ('e1', 'deepseek', 'm-alpha', 'openai_chat', 10, 1);"
            "INSERT INTO model_groups VALUES ('m-alpha', 'Alpha', '说明', 1, 64000, 4096, 'priority', 1);"
            "INSERT INTO model_group_visibility VALUES ('m-alpha', 'org-a');"
        )
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER, user_id TEXT, organization_id TEXT);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "INSERT INTO organizations VALUES ('org-a', 't1', 'internal', 1, '研发');"
            "INSERT INTO organizations VALUES ('org-b', 't1', 'external', 1, '外部');"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('k1', 't1', 'h1', 1, 'sub-1', 'org-a');"
        )
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit(); conn.close()

        self.ctx = self._ctx_for(self.root_id, "root")
        self.run_admin_calls = []
        self.sub_plan_calls = []
        self.sub_apply_calls = []
        self.write_events = []
        self.reload_calls = []
        self.apply_code = 0
        self.apply_report = {"ok": True, "changes": [], "reload_required": True}

        async def fake_run_admin(doc, plan_only):
            ops = [op.get("op") for op in doc.get("ops", []) if isinstance(op, dict)]
            self.run_admin_calls.append({"doc": doc, "plan_only": plan_only, "ops": ops})
            if plan_only:
                report = {"ok": True, "changes": [{"op": op} for op in ops], "reload_required": True}
                return 0, report, None, None
            self.write_events.append(("admin", tuple(ops)))
            return self.apply_code, self.apply_report, None, None

        def fake_sub_plan(ops, change_id, admin_db, registry_db):
            names = [op.get("op") for op in ops if isinstance(op, dict)]
            self.sub_plan_calls.append((tuple(names), change_id))
            report = {"ok": True, "changes": [{"op": name} for name in names], "reload_required": True}
            return 0, report, None

        def fake_sub_apply(doc, admin_db, registry_db, usage_db):
            ops = [op.get("op") for op in doc.get("ops", []) if isinstance(op, dict)]
            self.sub_apply_calls.append((tuple(ops), doc.get("change_id")))
            self.write_events.append(("subscription", tuple(ops)))
            return 0, self.apply_report, None

        async def fake_gateway_reload():
            self.reload_calls.append("reload")
            return {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id: self.perm.get_role(account_id)),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main.subscription_service, "plan_change", side_effect=fake_sub_plan),
            mock.patch.object(main.subscription_service, "apply_change", side_effect=fake_sub_apply),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(60, 10, 300)),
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

    def _ctx_for(self, account_id: str, login_name: str) -> dict:
        return {
            "account_id": account_id, "login_name": login_name, "display_name": login_name,
            "kind": "internal", "session_id": "sess-1",
        }

    async def _plan(self, op: dict, reason: str = "治理变更测试"):
        return await self.client.post("/api/change/plan", json={"ops": [op], "reason": reason})

    async def _reauth(self, change_token: str, password: str):
        return await self.client.post("/api/auth/reauth", json={"change_token": change_token, "password": password})

    async def _apply(self, change_token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post("/api/change/apply", json={"change_token": change_token}, headers=headers)

    async def _auth_events(self):
        response = await self.client.get("/api/auth/events?limit=50")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json().get("events", [])

    # ── AC-1：治理写操作必须完成当前密码二次验证 ───────────────────────────

    async def test_governance_plan_marks_reauth_required_for_all_five_ops(self):
        sensitive = main._sensitive_ops([{"op": op} for op in EXISTING_SENSITIVE_OPS])
        self.assertEqual(sensitive, sorted(EXISTING_SENSITIVE_OPS), "既有 22 项敏感操作保持原验证")
        for name, op in GOVERNANCE_OPS:
            response = await self._plan(op)
            self.assertEqual(response.status_code, 200, f"{name}: {response.text}")
            body = response.json()
            reauth = body.get("reauth") or {}
            self.assertTrue(reauth.get("required"), f"{name} 计划必须标记需要二次验证")
            self.assertEqual(reauth.get("ops"), [name], f"{name} 二次验证操作列表")
            self.assertEqual(reauth.get("ttl_seconds"), main.REAUTH_TTL_SECONDS)
            self.assertTrue(body.get("change_token"), f"{name} 计划应返回 change_token")

    async def test_governance_apply_rejects_missing_or_wrong_reauth_without_write_or_reload(self):
        for name, op in GOVERNANCE_OPS:
            self.write_events.clear()
            self.reload_calls.clear()
            plan = await self._plan(op)
            self.assertEqual(plan.status_code, 200, plan.text)
            token = plan.json()["change_token"]

            missing = await self._apply(token)
            self.assertEqual(missing.status_code, 403, f"{name} 缺凭证应拒绝: {missing.text}")
            self.assertEqual(missing.json()["error"], "reauth_required")
            self.assertEqual(missing.json()["ops"], [name])
            self.assertEqual(self.write_events, [], f"{name} 未验证不得落库")
            self.assertEqual(self.reload_calls, [], f"{name} 未验证不得重载")

            wrong = await self._reauth(token, WRONG_PASSWORD)
            self.assertEqual(wrong.status_code, 401, f"{name} 错密码应拒绝: {wrong.text}")
            self.assertEqual(wrong.json()["error"], "invalid_credentials")
            self.assertEqual(self.write_events, [], f"{name} 错密码不得落库")
            self.assertEqual(self.reload_calls, [])

            forged = await self._apply(token, "forged-reauth-token")
            self.assertEqual(forged.status_code, 403, f"{name} 伪造凭证应拒绝: {forged.text}")
            self.assertEqual(forged.json()["error"], "reauth_invalid")
            self.assertEqual(self.write_events, [], f"{name} 伪造凭证不得落库")
            self.assertEqual(self.reload_calls, [])

    async def test_governance_reauth_success_applies_once_and_never_leaks_credentials(self):
        op = dict(GOVERNANCE_OPS[2][1])  # quota.upsert
        plan = await self._plan(op)
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertEqual(self.write_events, [], "计划阶段不落库")
        self.assertEqual(self.reload_calls, [], "计划阶段不重载")

        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401)
        self.assertNotIn(PASSWORD, wrong.text)
        self.assertEqual(self.write_events, [], "错密码后取消/不应用零变化")

        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        self.assertGreaterEqual(len(proof), 20)
        self.assertEqual(issued.json()["expires_in"], main.REAUTH_TTL_SECONDS)
        self.assertNotIn(PASSWORD, issued.text, "二次验证响应不回显当前密码")

        conn = sqlite3.connect(self.admin)
        rows = conn.execute("SELECT token_hash FROM admin_reauth_tokens").fetchall()
        conn.close()
        self.assertTrue(rows)
        self.assertTrue(all(len(row[0]) == 64 and proof not in row[0] for row in rows), "库里只存哈希")

        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(self.write_events, [("admin", ("quota.upsert",))], "正确密码后落库一次")
        self.assertEqual(self.reload_calls, ["reload"], "落库后按计划重载")
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(proof, applied.text)

        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, "同一计划不能重复应用")
        self.assertEqual(len(self.write_events), 1, "重放不得再次落库")

        events = await self._auth_events()
        reauth_events = [e for e in events if e.get("event") in ("reauth_failed", "reauth_success")]
        self.assertTrue(any(e["event"] == "reauth_failed" and e["result"] == "failed" for e in reauth_events))
        self.assertTrue(any(e["event"] == "reauth_success" and e["result"] == "success" for e in reauth_events))
        serialized = json.dumps(reauth_events, ensure_ascii=False)
        self.assertNotIn(PASSWORD, serialized, "审计不记当前密码")
        self.assertNotIn(WRONG_PASSWORD, serialized, "审计不记错误密码")
        self.assertNotIn(proof, serialized, "审计不记凭证明文")

    async def test_failed_apply_keeps_plan_but_consumes_reauth_token(self):
        op = dict(GOVERNANCE_OPS[4][1])  # model_group.upsert
        plan = await self._plan(op)
        token = plan.json()["change_token"]
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]

        self.apply_code = 2
        self.apply_report = {"ok": False, "errors": ["模拟落库冲突"], "reload_required": False}
        failed = await self._apply(token, proof)
        self.assertEqual(failed.status_code, 422, failed.text)
        self.assertEqual(failed.json()["exit_code"], 2)
        self.assertIn(token, main._plans, "应用失败不消耗计划，可重试同一计划")
        self.assertEqual(self.reload_calls, [], "失败不重载")

        reused = await self._apply(token, proof)
        self.assertEqual(reused.status_code, 403, "凭证已核销，重试须重新输入当前密码")
        self.assertEqual(reused.json()["error"], "reauth_consumed")

        self.apply_code = 0
        self.apply_report = {"ok": True, "changes": [], "reload_required": True}
        reissued = await self._reauth(token, PASSWORD)
        self.assertEqual(reissued.status_code, 200, reissued.text)
        retried = await self._apply(token, reissued.json()["reauth_token"])
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["exit_code"], 0)
        self.assertEqual(self.reload_calls, ["reload"])

    # ── AC-2：页面路径与直接执行入口执行同一二次验证规则 ─────────────────────

    async def test_direct_entry_reauth_matrix_is_consistent_for_all_governance_ops(self):
        matrix = []
        for name, op in GOVERNANCE_OPS:
            self.write_events.clear()
            self.reload_calls.clear()
            plan_a = await self._plan(op)
            plan_b = await self._plan(op)
            self.assertEqual(plan_a.status_code, 200, plan_a.text)
            self.assertEqual(plan_b.status_code, 200, plan_b.text)
            token_a = plan_a.json()["change_token"]
            token_b = plan_b.json()["change_token"]

            no_proof = await self._apply(token_a)
            wrong = await self._reauth(token_a, WRONG_PASSWORD)
            issued = await self._reauth(token_a, PASSWORD)
            self.assertEqual(issued.status_code, 200, issued.text)
            proof = issued.json()["reauth_token"]
            cross = await self._apply(token_b, proof)
            ok = await self._apply(token_a, proof)
            self.assertEqual(ok.status_code, 200, f"{name}: {ok.text}")

            self.assertEqual(no_proof.status_code, 403, name)
            self.assertEqual(no_proof.json()["error"], "reauth_required", name)
            self.assertEqual(wrong.status_code, 401, name)
            self.assertEqual(wrong.json()["error"], "invalid_credentials", name)
            self.assertEqual(cross.status_code, 403, name)
            self.assertEqual(cross.json()["error"], "reauth_scope_mismatch", name)
            self.assertEqual(ok.json()["exit_code"], 0, name)
            self.assertEqual(len(self.write_events), 1, f"{name} 只落库一次")
            self.assertEqual(self.write_events[0][1], (name,), name)
            self.assertEqual(len(self.reload_calls), 1, f"{name} 只重载一次")
            matrix.append((name, no_proof.status_code, wrong.status_code, cross.status_code, ok.status_code))

        outcomes = {row[1:] for row in matrix}
        self.assertEqual(len(outcomes), 1, f"五类治理操作接受/拒绝结果一致：{matrix}")
        self.assertEqual(next(iter(outcomes)), (403, 401, 403, 200))

    async def test_permission_checked_before_reauth_for_governance_ops(self):
        self.ctx = self._ctx_for(self.cost_id, "cost")
        binding_op = dict(GOVERNANCE_OPS[0][1])
        quota_op = dict(GOVERNANCE_OPS[2][1])
        group_op = dict(GOVERNANCE_OPS[4][1])

        denied_binding = await self._plan(binding_op)
        self.assertEqual(denied_binding.status_code, 403, denied_binding.text)
        self.assertEqual(denied_binding.json()["error"], "forbidden")
        denied_group = await self._plan(group_op)
        self.assertEqual(denied_group.status_code, 403, denied_group.text)
        self.assertEqual(denied_group.json()["error"], "forbidden")

        quota_plan = await self._plan(quota_op)
        self.assertEqual(quota_plan.status_code, 200, quota_plan.text)
        self.assertTrue(quota_plan.json()["reauth"]["required"], "成本管理员配额写需二次验证")
        quota_token = quota_plan.json()["change_token"]
        quota_issued = await self._reauth(quota_token, PASSWORD)
        self.assertEqual(quota_issued.status_code, 200, quota_issued.text)
        quota_apply = await self._apply(quota_token, quota_issued.json()["reauth_token"])
        self.assertEqual(quota_apply.status_code, 200, quota_apply.text)

        # 平台管理员先出一份订阅绑定计划；无权限角色直接调 apply 先被权限拒绝，而不是提示输入密码
        self.ctx = self._ctx_for(self.root_id, "root")
        root_plan = await self._plan(binding_op)
        self.assertEqual(root_plan.status_code, 200, root_plan.text)
        self.ctx = self._ctx_for(self.cost_id, "cost")
        self.write_events.clear()
        denied_apply = await self._apply(root_plan.json()["change_token"])
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(denied_apply.json()["error"], "forbidden")
        self.assertEqual(denied_apply.json().get("action"), "config.write")
        self.assertEqual(self.write_events, [], "无权限不落库")

    async def test_existing_sensitive_and_plain_ops_unchanged(self):
        sensitive_plan = await self._plan({"op": "key.create", "subject_id": "sub-1"})
        self.assertEqual(sensitive_plan.status_code, 200, sensitive_plan.text)
        self.assertTrue(sensitive_plan.json()["reauth"]["required"])
        self.assertEqual(sensitive_plan.json()["reauth"]["ops"], ["key.create"])
        missing = await self._apply(sensitive_plan.json()["change_token"])
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "reauth_required")

        plain_plan = await self._plan({"op": "setting.upsert", "key": "usage.day_offset", "value": "UTC"})
        self.assertEqual(plain_plan.status_code, 200, plain_plan.text)
        self.assertFalse(plain_plan.json()["reauth"]["required"])
        self.assertEqual(plain_plan.json()["reauth"]["ops"], [])
        plain_token = plain_plan.json()["change_token"]
        not_needed = await self._reauth(plain_token, PASSWORD)
        self.assertEqual(not_needed.status_code, 422)
        self.assertEqual(not_needed.json()["error"], "reauth_not_required")
        plain_apply = await self._apply(plain_token)
        self.assertEqual(plain_apply.status_code, 200, plain_apply.text)


if __name__ == "__main__":
    unittest.main()
