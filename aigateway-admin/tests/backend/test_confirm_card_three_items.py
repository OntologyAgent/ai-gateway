"""议题 #243：确认卡三项门禁、身份影响面与重载失败分展（后端）。

对应已审设计 docs/design/243-确认卡三项与重载失败结果.md：
- AC-1：未接用量库时身份库变更影响面可用、三项齐备可签发并落库（历史能力守卫）；
- AC-2：/api/change/plan 在 report.ok 后核对 changes 非空、impact.available 为真、
  reload_required 为布尔，缺任一项不签发 change_token 且不写内存计划表；/api/change/apply
  只认计划表里的 token，空或伪造 token 返回 422 且不落库；
- AC-3：落库成功与重载失败分开返回，重载失败记审计，重试（/api/gateway/reload）成功后
  记成功审计；不需要重载的变更不调用重载也不记重载审计。
"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx
from fastapi.responses import JSONResponse

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore

PASSWORD = "StrongPassw0rd!"


class ConfirmCardThreeItemsTests(unittest.IsolatedAsyncioTestCase):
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
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT, enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER,"
            " PRIMARY KEY (user_id, organization_id));"
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER,"
            " PRIMARY KEY (team_id, user_id));"
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER, kill_switch INTEGER DEFAULT 0);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER,"
            " expires_at TEXT, key_prefix TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,"
            " agent_id TEXT, is_service_account INTEGER DEFAULT 0);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');"
            "INSERT INTO users (id, tenant_id, enabled, status) VALUES ('sub-1','t1',1,'active');"
            "INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('sub-1','org-a',1);"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id)"
            " VALUES ('k1','t1','h1',1,NULL,'agw-one','sub-1','org-a');"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,"
            " virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER,"
            " failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,"
            " not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.plan_result = (
            0,
            {"ok": True, "changes": [{"op": "setting.upsert", "id": "usage.day_offset"}], "reload_required": True},
            None,
            None,
        )
        self.apply_result = (
            0,
            {"ok": True, "changes": [{"op": "setting.upsert", "id": "usage.day_offset"}], "reload_required": True},
            None,
            None,
        )
        self.run_admin_calls = []

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append((doc, plan_only))
            return self.plan_result if plan_only else self.apply_result

        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 2}
        )
        self.record_reload = mock.AsyncMock()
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
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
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

    async def test_ac1_identity_change_plan_available_without_usage_db(self):
        cases = (
            ("user.upsert", {"op": "user.upsert", "id": "sub-1"}),
            ("team.upsert", {"op": "team.upsert", "id": "tm-1"}),
            ("project.upsert", {"op": "project.upsert", "id": "p-1"}),
            ("agent.upsert", {"op": "agent.upsert", "id": "ag-1"}),
            (
                "org.member.upsert",
                {"op": "org.member.upsert", "id": "sub-1@org-a", "user_id": "sub-1", "organization_id": "org-a"},
            ),
            ("key.revoke", {"op": "key.revoke", "id": "k1"}),
        )
        with mock.patch.object(main, "USAGE_DB", ""):
            for op, change in cases:
                with self.subTest(op=op):
                    self.plan_result = (
                        0,
                        {"ok": True, "changes": [change], "reload_required": False},
                        None,
                        None,
                    )
                    response = await self.client.post(
                        "/api/change/plan", json={"ops": [change], "reason": "身份库变更"}
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    body = response.json()
                    self.assertTrue(body["report"]["ok"])
                    self.assertTrue(body["impact"]["available"], body["impact"])
                    self.assertEqual(body["impact"]["model_groups"], [])
                    self.assertTrue(body["change_token"], f"{op} 三项齐备应签发 change_token")
                    self.assertIn(body["change_token"], main._plans)

    async def test_ac1_identity_change_apply_persists_with_three_items(self):
        change = {"op": "user.upsert", "id": "sub-1"}
        self.plan_result = (0, {"ok": True, "changes": [change], "reload_required": False}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [change], "reload_required": False}, None, None)
        with mock.patch.object(main, "USAGE_DB", ""):
            plan = await self.client.post("/api/change/plan", json={"ops": [change], "reason": "身份库变更"})
            self.assertEqual(plan.status_code, 200, plan.text)
            token = plan.json()["change_token"]
            self.assertTrue(token, "身份库变更三项齐备应可签发")
            applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(body["reload"], {"called": False, "ok": None, "detail": None})
        self.assertEqual([call[1] for call in self.run_admin_calls], [True, False])
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

    async def test_ac2_plan_withholds_token_without_changes(self):
        self.plan_result = (0, {"ok": True, "changes": [], "reload_required": True}, None, None)
        response = await self.client.post(
            "/api/change/plan", json={"ops": [{"op": "setting.upsert", "key": "usage.day_offset"}], "reason": "空改动"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["report"]["ok"])
        self.assertIn("change_token", body)
        self.assertIsNone(body["change_token"], "changes 为空不得签发 change_token")
        self.assertEqual(
            {"change_id", "report", "impact", "exit_code", "change_token", "reauth"} - set(body),
            set(),
            "缺项时响应字段形状不变，只把 change_token 置空",
        )
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(main._plans, {}, "缺项时不得写入内存计划表")
        self.assertEqual(len(self.run_admin_calls), 1, "只运行了预览")

        applied = await self.client.post("/api/change/apply", json={"change_token": ""})
        self.assertEqual(applied.status_code, 422)
        self.assertEqual(applied.json()["error"], "change_token_invalid")
        self.assertEqual(len(self.run_admin_calls), 1, "未签发 token 时 apply 不得执行落库")

    async def test_ac2_plan_withholds_token_when_impact_unavailable_and_recovers_when_ready(self):
        change = {"op": "endpoint.upsert", "id": "e1", "after": {"model_name": "m-alpha"}}
        self.plan_result = (0, {"ok": True, "changes": [change], "reload_required": True}, None, None)
        ops = [{"op": "endpoint.upsert", "id": "e1"}]
        with mock.patch.object(main, "USAGE_DB", ""):
            blocked = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "模型类变更"})
        self.assertEqual(blocked.status_code, 200, blocked.text)
        blocked_body = blocked.json()
        self.assertTrue(blocked_body["report"]["ok"])
        self.assertFalse(blocked_body["impact"]["available"])
        self.assertEqual(blocked_body["impact"]["reason"], "usage_db_not_configured")
        self.assertIsNone(blocked_body["change_token"], "影响面不可用时不得签发 change_token")
        self.assertEqual(main._plans, {})

        forged = await self.client.post("/api/change/apply", json={"change_token": "nope"})
        self.assertEqual(forged.status_code, 422)
        self.assertEqual(forged.json()["error"], "change_token_invalid")
        self.assertEqual(len(self.run_admin_calls), 1, "被拒绝的 apply 不得执行落库")

        self.apply_result = (0, {"ok": True, "changes": [change], "reload_required": True}, None, None)
        ready = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "模型类变更"})
        self.assertEqual(ready.status_code, 200, ready.text)
        ready_body = ready.json()
        self.assertTrue(ready_body["impact"]["available"], ready_body["impact"])
        token = ready_body["change_token"]
        self.assertTrue(token, "补齐三项后应签发 change_token")
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)

    async def test_ac2_plan_withholds_token_when_reload_required_missing_or_non_bool(self):
        ops = [{"op": "setting.upsert", "key": "usage.day_offset"}]
        base_report = {"ok": True, "changes": [{"op": "setting.upsert", "id": "usage.day_offset"}]}
        variants = (
            ("missing", {}),
            ("null", {"reload_required": None}),
            ("string", {"reload_required": "true"}),
            ("number", {"reload_required": 1}),
        )
        for label, extra in variants:
            with self.subTest(reload_required=label):
                main._plans.clear()
                self.plan_result = (0, {**base_report, **extra}, None, None)
                response = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "缺重载项"})
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body["report"]["ok"])
                self.assertIsNone(body["change_token"], f"reload_required={label} 时不得签发 change_token")
                self.assertEqual(main._plans, {})

    async def test_ac2_apply_rejects_empty_and_forged_token_without_writing(self):
        for payload in ({}, {"change_token": ""}, {"change_token": "forged-token"}):
            with self.subTest(payload=payload):
                response = await self.client.post("/api/change/apply", json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["error"], "change_token_invalid")
                self.assertEqual(response.json()["detail"], "先预览再应用")
        self.assertEqual(self.run_admin_calls, [], "空或伪造 token 不得触发落库")
        self.assertEqual(main._plans, {})

    async def test_ac2_plan_issues_token_when_three_items_ready_and_apply_persists(self):
        change = {"op": "setting.upsert", "id": "usage.day_offset"}
        self.plan_result = (0, {"ok": True, "changes": [change], "reload_required": True}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [change], "reload_required": True}, None, None)
        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "setting.upsert", "key": "usage.day_offset"}], "reason": "改时区"},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        self.assertTrue(body["impact"]["available"])
        self.assertIsInstance(body["report"]["reload_required"], bool)
        token = body["change_token"]
        self.assertTrue(token)
        self.assertIn("expires_in", body)
        self.assertIn(token, main._plans)

        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["reload"], {"called": True, "ok": True, "detail": None, "endpoint_count": 2})
        self.assertNotIn(token, main._plans)
        self.assertEqual([call[1] for call in self.run_admin_calls], [True, False])
        self.record_reload.assert_awaited_once()
        self.assertEqual(
            self.record_reload.await_args.args[1],
            {"called": True, "ok": True, "detail": None, "endpoint_count": 2},
        )
        self.assertEqual(self.record_reload.await_args.args[2], result["change_id"])
        replay = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(replay.status_code, 422)

    async def test_ac3_apply_reload_failure_keeps_persisted_result_and_records_failed_then_success_reload_audit(self):
        failure = {"called": True, "ok": False, "detail": "gateway_unreachable: ConnectError"}
        self.gateway_reload = mock.AsyncMock(return_value=failure)
        change = {"op": "setting.upsert", "id": "usage.day_offset"}
        self.plan_result = (0, {"ok": True, "changes": [change], "reload_required": True}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [change], "reload_required": True}, None, None)
        with mock.patch.object(main, "_gateway_reload", new=self.gateway_reload):
            plan = await self.client.post(
                "/api/change/plan",
                json={"ops": [{"op": "setting.upsert", "key": "usage.day_offset"}], "reason": "改时区"},
            )
            self.assertEqual(plan.status_code, 200, plan.text)
            token = plan.json()["change_token"]
            applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0, "落库成功不因重载失败而改写")
        self.assertTrue(body["report"]["ok"])
        self.assertEqual(body["reload"], failure, "重载失败结果分开返回")
        replay = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(replay.status_code, 422, "已落库的计划不得重复应用")
        self.record_reload.assert_awaited_once()
        self.assertEqual(self.record_reload.await_args.args[1], failure)
        self.assertEqual(self.record_reload.await_args.args[2], body["change_id"])

        # 重试走现有 /api/gateway/reload：成功后记第二次成功审计，审计里有失败与成功两条重载记录。
        success_response = JSONResponse(
            {
                "reloaded": True,
                "endpoint_count": 2,
                "content_hash": "abc",
                "loaded_at": "2026-12-30T00:00:00Z",
                "group_count": 1,
            }
        )
        forward = mock.AsyncMock(return_value=success_response)
        preview = await self.client.post("/api/confirm/preview", json={"kind": "reload", "target": "gateway"})
        self.assertEqual(preview.status_code, 200, preview.text)
        confirm_token = preview.json()["confirm_token"]
        self.assertTrue(confirm_token, "重试重载须先取一次性确认令牌")
        with mock.patch.object(main, "_forward", new=forward):
            retried = await self.client.post("/api/gateway/reload", headers={"X-Confirm-Token": confirm_token})
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(self.record_reload.await_count, 2)
        second = self.record_reload.await_args_list[1]
        self.assertEqual(second.args[1], {"ok": True, "endpoint_count": 2})
        self.assertIsNone(second.args[2])
        self.assertEqual(second.kwargs.get("actor"), self.root_id)

    async def test_ac3_apply_without_reload_does_not_call_reload_or_record_audit(self):
        change = {"op": "user.upsert", "id": "sub-1"}
        self.plan_result = (0, {"ok": True, "changes": [change], "reload_required": False}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [change], "reload_required": False}, None, None)
        plan = await self.client.post("/api/change/plan", json={"ops": [change], "reason": "不需要重载"})
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(body["reload"], {"called": False, "ok": None, "detail": None})
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
