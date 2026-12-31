"""议题 #235：写操作统一确认卡与确认层。

覆盖：
- AC-1 服务端三项投影（改了什么 / 影响哪些模型组 / 是否需要重载）、缺项不签发令牌、
  19 条独立写路由的一次性确认令牌门禁（缺失 / 无效 / 过期 / 作用域不匹配 / 已使用）；
- AC-2 页面与对话共用同一预览投影，确认后两侧审计字段一致；
- AC-3 确认后仍走既有受控执行路径；重载失败可区分并可重试；敏感操作二次验证不可绕过；
  统一确认审计 write_confirmed 可查询且不含口令与令牌。

测试全部使用临时 SQLite 库与桩，不访问网络或真实库。
"""

from __future__ import annotations

import json
import sqlite3
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx
from fastapi.responses import JSONResponse

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.subscriptions import lifecycle as lifecycle_module

PASSWORD = "StrongPassw0rd!"
NEW_PASSWORD = "NewStrongPassw0rd!"

CHANNEL_BODY = {
    "id": "ops-webhook",
    "kind": "webhook",
    "name": "运维群",
    "enabled": True,
    "config": {"url_ref": "ALERT_WEBHOOK_URL"},
}


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (
            id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER, type TEXT
        );
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
            upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE admin_changes (
            change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT,
            reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]',
            category TEXT NOT NULL DEFAULT 'config', scope TEXT,
            detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
        );
        """
    )
    conn.execute(
        "INSERT INTO providers (id, name, credential_ref, enabled, type) "
        "VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek')"
    )
    conn.execute(
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, "
        "base_url, model_kind, priority, enabled) VALUES "
        "('e1','deepseek','m-alpha','openai_chat','m-alpha','https://api.deepseek.com/v1','chat',100,1)"
    )
    conn.execute("INSERT INTO settings (key, value) VALUES ('usage.day_offset','0')")
    conn.commit()
    conn.close()


def _usage_db(path: Path) -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE usage_daily (
            day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
            virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
            status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
            tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
            not_captured INTEGER, last_ts TEXT,
            PRIMARY KEY (day, org_id, org_kind, project_id, application_id,
                         virtual_key_id, model, provider, endpoint_id, status_code)
        );
        """
    )
    conn.execute("INSERT INTO usage_meta (key, value) VALUES ('day_offset_minutes','0')")
    conn.execute(
        "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (today, "org-a", "internal", "p-1", "app-1", "k-1", "m-alpha", "deepseek", "e1",
         200, 1, 0, 0, 10, 5, 0, 0, f"{today}T00:00:00Z"),
    )
    conn.commit()
    conn.close()


class UnifiedConfirmTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        self.root_id = self._make_account("root", "platform_admin")
        self.admin2_id = self._make_account("root2", "platform_admin")
        self.viewer_id = self._make_account("viewer", "internal_readonly")
        self.bob_id = self._make_account("bob", "ops")
        _registry_db(self.registry)
        sqlite3.connect(self.keys).close()
        _usage_db(self.usage)
        self._seed_alert_rule()

        self.current_ctx = {
            "account_id": self.root_id, "login_name": "root", "display_name": "Root",
            "kind": "internal", "session_id": "sess-root", "must_change_password": False,
        }
        self.viewer_ctx = {
            "account_id": self.viewer_id, "login_name": "viewer", "display_name": "Viewer",
            "kind": "internal", "session_id": "sess-viewer", "must_change_password": False,
        }
        self.admin2_ctx = {
            "account_id": self.admin2_id, "login_name": "root2", "display_name": "Root2",
            "kind": "internal", "session_id": "sess-root2", "must_change_password": False,
        }
        self.roles = {
            self.root_id: "platform_admin",
            self.admin2_id: "platform_admin",
            self.viewer_id: "internal_readonly",
            self.bob_id: "ops",
        }
        self.plans: dict = {}
        self.run_admin = mock.AsyncMock(
            return_value=(0, {"ok": True, "changes": [], "reload_required": False}, None, None)
        )
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 2}
        )
        self.record_reload = mock.AsyncMock()
        self.forward = mock.AsyncMock(
            return_value=JSONResponse(
                {"reloaded": True, "endpoint_count": 2, "group_count": 1,
                 "content_hash": "h-1", "loaded_at": "2026-12-30T00:00:00Z"}
            )
        )
        self.lifecycle_run = mock.AsyncMock(
            return_value={"ok": True, "status": "done", "checked": 0, "renewed": 0,
                          "invalidated": 0, "skipped": 0, "failed": 0, "actions": []}
        )
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BIN", "fake-gateway-bin"),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "PLAN_TTL_SECONDS", 600),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(main, "_session", side_effect=lambda request: self.current_ctx),
            mock.patch.object(
                main, "_role_of",
                side_effect=lambda account_id=None: self.roles.get(
                    account_id or (self.current_ctx or {}).get("account_id")
                ),
            ),
            mock.patch.object(main, "_run_admin", new=self.run_admin),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_forward", new=self.forward),
            mock.patch.object(lifecycle_module, "run_once", new=self.lifecycle_run),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    # ── 夹具 ──────────────────────────────────────────────

    def _make_account(self, login_name: str, role: str) -> str:
        account, invite = self.store.create_account(
            login_name, "internal", login_name.title(), created_by="bootstrap"
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

    def _seed_alert_rule(self) -> None:
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, "
            "recipients_json, subscriber_roles_json, updated_by, updated_at) "
            "VALUES ('r1','quota_threshold','配额阈值告警',1,'{\"thresholds\":[50,80,100]}','[]','[]','[]','root','2026-12-30T00:00:00Z')"
        )
        conn.commit()
        conn.close()

    def _count(self, db: Path, table: str, where: str = "", args: tuple = ()) -> int:
        conn = sqlite3.connect(db)
        try:
            sql = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
            return int(conn.execute(sql, args).fetchone()[0])
        finally:
            conn.close()

    def _events(self, event: str = "write_confirmed") -> list[dict]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM admin_auth_events WHERE event=? ORDER BY id", (event,)
            ).fetchall()
        finally:
            conn.close()
        items = []
        for row in rows:
            item = dict(row)
            if item.get("detail"):
                try:
                    item["detail"] = json.loads(item["detail"])
                except ValueError:
                    pass
            items.append(item)
        return items

    async def _preview(self, kind: str, target: str | None = None, params: dict | None = None):
        payload: dict = {"kind": kind}
        if target is not None:
            payload["target"] = target
        if params is not None:
            payload["params"] = params
        return await self.client.post("/api/confirm/preview", json=payload)

    async def _token(self, kind: str, target: str, params: dict | None = None) -> str:
        response = await self._preview(kind, target, params)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body.get("confirm", {}).get("confirmable"), body)
        token = body.get("confirm_token")
        self.assertTrue(isinstance(token, str) and len(token) >= 16, body)
        return token

    def _assert_confirm_shape(self, confirm: dict) -> None:
        for key in ("what", "model_groups", "reload", "confirmable", "missing"):
            self.assertIn(key, confirm)
        self.assertIsInstance(confirm["what"], str)
        self.assertIsInstance(confirm["model_groups"], str)
        self.assertIsInstance(confirm["reload"], str)
        self.assertIsInstance(confirm["confirmable"], bool)
        self.assertIsInstance(confirm["missing"], list)

    # ── AC-1 ──────────────────────────────────────────────

    async def test_ac1_preview_three_items_for_independent_kinds_without_side_effects(self):
        before = {
            "auth_events": self._count(self.admin, "admin_auth_events"),
            "channels": self._count(self.admin, "notification_channels"),
            "changes": self._count(self.registry, "admin_changes"),
        }
        rule_body = {
            "id": "r1", "kind": "quota_threshold", "name": "配额阈值告警", "enabled": False,
            "config": {"thresholds": [50, 80, 100]}, "channel_ids": [],
            "recipients": [], "subscriber_roles": [],
        }
        cases = [
            ("alert_channel_upsert", "ops-webhook", CHANNEL_BODY,
             ("ops-webhook", "运维群"), "不需要"),
            ("alert_rule_upsert", "r1", rule_body, ("r1", "配额阈值告警"), "不需要"),
            ("backup", "backups", {}, None, "不需要"),
            ("reload", "gateway", {}, None, "需要"),
            ("cost_allocation_run", "2026-12", {"period": "2026-12"},
             ("2026-12",), "不需要"),
            ("subscription_lifecycle_run", "subscriptions", {}, None, "不需要"),
            ("account_disable", self.bob_id, {"id": self.bob_id},
             (self.bob_id, "bob", "Bob"), "不需要"),
        ]
        tokens = set()
        for kind, target, params, expect_what, reload_expect in cases:
            response = await self._preview(kind, target, params)
            self.assertEqual(response.status_code, 200, f"{kind}: {response.text}")
            body = response.json()
            self.assertIn("confirm", body, f"{kind} 响应缺少 confirm: {body}")
            confirm = body["confirm"]
            self._assert_confirm_shape(confirm)
            self.assertTrue(confirm["confirmable"], f"{kind}: {confirm}")
            self.assertEqual(confirm["missing"], [], f"{kind}: {confirm}")
            self.assertTrue(confirm["what"].strip(), f"{kind}: what 为空")
            if expect_what is not None:
                self.assertTrue(
                    any(item in confirm["what"] for item in expect_what),
                    f"{kind}: what 未写明动作与目标: {confirm['what']}",
                )
            self.assertTrue(
                confirm["model_groups"].startswith("不涉及"),
                f"{kind} 应写明不涉及及原因: {confirm['model_groups']}",
            )
            self.assertGreater(len(confirm["model_groups"]), len("不涉及"), f"{kind}: 缺原因")
            if reload_expect == "需要":
                self.assertIn("需要", confirm["reload"], f"{kind}: {confirm['reload']}")
                self.assertNotIn("不需要", confirm["reload"], f"{kind}: {confirm['reload']}")
            else:
                self.assertIn("不需要", confirm["reload"], f"{kind}: {confirm['reload']}")
            token = body.get("confirm_token")
            self.assertTrue(isinstance(token, str) and len(token) >= 16, f"{kind}: {body}")
            tokens.add(token)
        self.assertEqual(len(tokens), len(cases), "每次预览应签发不同令牌")
        self.assertEqual(before["auth_events"], self._count(self.admin, "admin_auth_events"))
        self.assertEqual(before["channels"], self._count(self.admin, "notification_channels"))
        self.assertEqual(before["changes"], self._count(self.registry, "admin_changes"))
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()
        self.forward.assert_not_awaited()

    async def test_ac1_preview_rejects_unknown_kind_missing_target_forbidden_and_unauthenticated(self):
        unknown = await self._preview("not_a_write_kind", "x", {})
        self.assertIn(unknown.status_code, (400, 422), unknown.text)
        self.assertIsNone(unknown.json().get("confirm_token"))

        missing_target = await self._preview("alert_channel_upsert", None, CHANNEL_BODY)
        self.assertIn(missing_target.status_code, (400, 422), missing_target.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 0)

        self.current_ctx = self.viewer_ctx
        denied = await self._preview("alert_channel_upsert", "ops-webhook", CHANNEL_BODY)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 0)

        self.current_ctx = None
        unauthenticated = await self._preview("backup", "backups", {})
        self.assertEqual(unauthenticated.status_code, 401, unauthenticated.text)

    async def test_ac1_independent_route_requires_single_use_scope_bound_token(self):
        endpoint = "/api/alerts/channels"
        no_token = await self.client.post(endpoint, json=CHANNEL_BODY)
        self.assertIn(no_token.status_code, (403, 422), no_token.text)
        self.assertEqual(no_token.json().get("error"), "confirm_required", no_token.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 0)

        bad_token = await self.client.post(
            endpoint, json=CHANNEL_BODY, headers={"X-Confirm-Token": "bogus-token"}
        )
        self.assertIn(bad_token.status_code, (403, 422), bad_token.text)
        self.assertEqual(bad_token.json().get("error"), "confirm_invalid", bad_token.text)

        token1 = await self._token("alert_channel_upsert", "ops-webhook", CHANNEL_BODY)
        other_body = {**CHANNEL_BODY, "id": "other-channel", "name": "其他渠道"}
        mismatch = await self.client.post(
            endpoint, json=other_body, headers={"X-Confirm-Token": token1}
        )
        self.assertIn(mismatch.status_code, (403, 422), mismatch.text)
        self.assertEqual(mismatch.json().get("error"), "confirm_scope_mismatch", mismatch.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 0)

        token2 = await self._token("alert_channel_upsert", "ops-webhook", CHANNEL_BODY)
        ok = await self.client.post(
            endpoint, json=CHANNEL_BODY, headers={"X-Confirm-Token": token2}
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 1)

        replay = await self.client.post(
            endpoint, json=CHANNEL_BODY, headers={"X-Confirm-Token": token2}
        )
        self.assertIn(replay.status_code, (403, 422), replay.text)
        self.assertEqual(replay.json().get("error"), "confirm_consumed", replay.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 1)

        backup_token = await self._token("backup", "backups", {})
        third_body = {**CHANNEL_BODY, "id": "third-channel", "name": "第三渠道"}
        wrong_kind = await self.client.post(
            endpoint, json=third_body, headers={"X-Confirm-Token": backup_token}
        )
        self.assertIn(wrong_kind.status_code, (403, 422), wrong_kind.text)
        self.assertEqual(wrong_kind.json().get("error"), "confirm_scope_mismatch", wrong_kind.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 1)

        token3 = await self._token("alert_channel_upsert", "third-channel", third_body)
        self.current_ctx = self.admin2_ctx
        wrong_account = await self.client.post(
            endpoint, json=third_body, headers={"X-Confirm-Token": token3}
        )
        self.assertIn(wrong_account.status_code, (403, 422), wrong_account.text)
        self.assertIn(
            wrong_account.json().get("error"),
            ("confirm_invalid", "confirm_scope_mismatch"),
            wrong_account.text,
        )
        self.current_ctx = {
            "account_id": self.root_id, "login_name": "root", "display_name": "Root",
            "kind": "internal", "session_id": "sess-root", "must_change_password": False,
        }
        self.assertEqual(self._count(self.admin, "notification_channels"), 1)

    async def test_ac1_expired_confirm_token_rejected(self):
        token = await self._token("alert_channel_upsert", "ops-webhook", CHANNEL_BODY)
        future = time.time() + 601
        with mock.patch("time.time", return_value=future):
            response = await self.client.post(
                "/api/alerts/channels", json=CHANNEL_BODY, headers={"X-Confirm-Token": token}
            )
        self.assertIn(response.status_code, (403, 422), response.text)
        self.assertEqual(response.json().get("error"), "confirm_expired", response.text)
        self.assertEqual(self._count(self.admin, "notification_channels"), 0)

    async def test_ac1_plan_confirm_missing_item_blocks_change_token_and_apply(self):
        ops = [{"op": "setting.upsert", "key": "usage.day_offset", "value": "UTC"}]
        change = {"op": "setting.upsert", "id": "usage.day_offset"}
        impact_ok = {
            "available": True, "reason": None, "model_groups": [], "organizations": [],
            "keys": 0, "calls": 0, "window_days": 30,
        }
        impact_missing = {
            "available": False, "reason": "usage_db_not_configured", "model_groups": [],
            "organizations": [], "keys": 0, "calls": 0, "window_days": 30,
        }
        scenarios = [
            ("what", {"ok": True, "changes": [], "reload_required": False}, impact_ok, "what"),
            ("model_groups", {"ok": True, "changes": [change], "reload_required": False},
             impact_missing, "model_groups"),
            ("reload", {"ok": True, "changes": [change]}, impact_ok, "reload"),
        ]
        for label, report, impact, field in scenarios:
            with self.subTest(missing=label):
                self.plans.clear()
                self.run_admin.reset_mock()
                self.run_admin.return_value = (0, report, None, None)
                with mock.patch.object(main, "_estimate_impact", return_value=impact):
                    response = await self.client.post(
                        "/api/change/plan", json={"ops": ops, "reason": "改时区"}
                    )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertIn("confirm", body, f"{label}: 计划响应缺少 confirm")
                confirm = body["confirm"]
                self._assert_confirm_shape(confirm)
                self.assertEqual(confirm[field], "", f"{label}: 缺项应为空字符串 {confirm}")
                self.assertFalse(confirm["confirmable"], f"{label}: {confirm}")
                self.assertTrue(confirm["missing"], f"{label}: 缺项应有原因 {confirm}")
                self.assertIsNone(body.get("change_token"), f"{label}: 缺项不得签发变更令牌")
                self.assertEqual(self.plans, {}, f"{label}: 缺项不得写入待应用计划")
                apply = await self.client.post("/api/change/apply", json={"change_token": "none"})
                self.assertIn(apply.status_code, (403, 422), apply.text)
                self.assertEqual(self.run_admin.await_count, 1, "只应有一次计划预览调用")
                self.assertIs(self.run_admin.await_args.kwargs.get("plan_only"), True)

        self.plans.clear()
        self.run_admin.reset_mock()
        self.run_admin.return_value = (
            0, {"ok": True, "changes": [change], "reload_required": True}, None, None
        )
        with mock.patch.object(main, "_estimate_impact", return_value=impact_ok):
            ok = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "改时区"})
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertIn("confirm", body, "可确认的计划响应缺少 confirm")
        confirm = body["confirm"]
        self._assert_confirm_shape(confirm)
        self.assertTrue(confirm["confirmable"], confirm)
        self.assertEqual(confirm["missing"], [])
        self.assertTrue(confirm["what"])
        self.assertTrue(confirm["model_groups"].startswith("不涉及"), confirm["model_groups"])
        self.assertIn("需要", confirm["reload"])
        self.assertTrue(body.get("change_token"))
        self.assertIn(body["change_token"], self.plans)

    # ── AC-2 ──────────────────────────────────────────────

    async def test_ac2_plan_and_independent_use_same_confirm_projection_and_audit(self):
        ops = [{"op": "setting.upsert", "key": "usage.day_offset", "value": "UTC"}]
        plan_report = {
            "ok": True, "changes": [{"op": "setting.upsert", "id": "usage.day_offset"}],
            "reload_required": True,
        }
        impact_ok = {
            "available": True, "reason": None, "model_groups": [], "organizations": [],
            "keys": 0, "calls": 0, "window_days": 30,
        }
        self.run_admin.side_effect = lambda doc, plan_only: (
            (0, plan_report, None, None)
            if plan_only
            else (0, {"ok": True, "reload_required": True}, None, None)
        )
        with mock.patch.object(main, "_estimate_impact", return_value=impact_ok):
            plan = await self.client.post(
                "/api/change/plan", json={"ops": ops, "reason": "改时区"}
            )
        self.assertEqual(plan.status_code, 200, plan.text)
        self.assertIn("confirm", plan.json(), "计划响应缺少 confirm")
        plan_confirm = plan.json()["confirm"]
        headers = {"User-Agent": "confirm-test/1.0"}
        applied = await self.client.post(
            "/api/change/apply", json={"change_token": plan.json()["change_token"]}, headers=headers
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.gateway_reload.assert_awaited()

        plan_events = self._events()
        self.assertTrue(plan_events, "计划应用后应写 write_confirmed 审计")
        plan_audit = plan_events[-1]
        self.assertEqual(plan_audit["actor_id"], self.root_id)
        self.assertEqual(plan_audit["source_ip"], "127.0.0.1")
        self.assertEqual(plan_audit["user_agent"], "confirm-test/1.0")
        self.assertEqual(plan_audit["result"], "success")
        plan_detail = plan_audit["detail"]
        required = {"kind", "target", "what", "model_groups", "reload", "execution_ref", "reload_ok"}
        self.assertTrue(required.issubset(plan_detail), plan_detail)
        self.assertTrue(plan_detail["kind"])
        self.assertEqual(plan_detail["what"], plan_confirm["what"])
        self.assertEqual(plan_detail["model_groups"], plan_confirm["model_groups"])
        self.assertEqual(plan_detail["reload"], plan_confirm["reload"])

        preview = await self._preview("alert_channel_upsert", "ops-webhook", CHANNEL_BODY)
        self.assertEqual(preview.status_code, 200, preview.text)
        independent_confirm = preview.json()["confirm"]
        token = preview.json()["confirm_token"]
        executed = await self.client.post(
            "/api/alerts/channels",
            json=CHANNEL_BODY,
            headers={"X-Confirm-Token": token, **headers},
        )
        self.assertEqual(executed.status_code, 200, executed.text)
        events = self._events()
        self.assertEqual(len(events), len(plan_events) + 1)
        independent_audit = events[-1]
        self.assertEqual(independent_audit["actor_id"], self.root_id)
        self.assertEqual(independent_audit["source_ip"], "127.0.0.1")
        self.assertEqual(independent_audit["user_agent"], "confirm-test/1.0")
        self.assertEqual(independent_audit["result"], "success")
        self.assertEqual(independent_audit["method"], "alert_channel_upsert")
        independent_detail = independent_audit["detail"]
        self.assertTrue(required.issubset(independent_detail), independent_detail)
        self.assertEqual(independent_detail["kind"], "alert_channel_upsert")
        self.assertEqual(independent_detail["target"], "ops-webhook")
        self.assertEqual(independent_detail["what"], independent_confirm["what"])
        self.assertEqual(independent_detail["model_groups"], independent_confirm["model_groups"])
        self.assertEqual(independent_detail["reload"], independent_confirm["reload"])
        self.assertEqual(
            set(plan_detail.keys()), set(independent_detail.keys()),
            "两条线确认审计字段应一致",
        )

    # ── AC-3 ──────────────────────────────────────────────

    async def test_ac3_confirmed_execution_controlled_reload_failure_and_retry(self):
        ops = [{"op": "setting.upsert", "key": "usage.day_offset", "value": "UTC"}]
        plan_report = {
            "ok": True, "changes": [{"op": "setting.upsert", "id": "usage.day_offset"}],
            "reload_required": True,
        }
        impact_ok = {
            "available": True, "reason": None, "model_groups": [], "organizations": [],
            "keys": 0, "calls": 0, "window_days": 30,
        }
        self.run_admin.side_effect = lambda doc, plan_only: (
            (0, plan_report, None, None)
            if plan_only
            else (0, {"ok": True, "reload_required": True}, None, None)
        )
        self.gateway_reload.return_value = {
            "called": True, "ok": False, "detail": "网关不可达",
        }
        with mock.patch.object(main, "_estimate_impact", return_value=impact_ok):
            plan = await self.client.post(
                "/api/change/plan", json={"ops": ops, "reason": "改时区"}
            )
        self.assertEqual(plan.status_code, 200, plan.text)
        applied = await self.client.post(
            "/api/change/apply", json={"change_token": plan.json()["change_token"]}
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertTrue(body["report"]["ok"], "落库成功应与重载失败分开")
        self.assertEqual(
            body["reload"], {"called": True, "ok": False, "detail": "网关不可达"}
        )
        self.assertTrue(
            any(call.kwargs.get("plan_only") is False for call in self.run_admin.await_args_list),
            "应用仍应走网关二进制执行路径",
        )

        token = await self._token("reload", "gateway", {})
        retried = await self.client.post(
            "/api/gateway/reload", headers={"X-Confirm-Token": token}
        )
        self.assertEqual(retried.status_code, 200, retried.text)
        self.forward.assert_awaited()
        self.record_reload.assert_awaited()
        reload_events = [e for e in self._events() if e.get("method") == "reload"]
        self.assertTrue(reload_events, "重试重载确认后应写 write_confirmed 审计")
        self.assertIs(reload_events[-1]["detail"].get("reload_ok"), True)

    async def test_ac3_sensitive_operations_require_reauth_and_zero_change(self):
        before_auth = self._count(self.admin, "admin_auth_events")

        self.lifecycle_run.reset_mock()
        token = await self._token("subscription_lifecycle_run", "subscriptions", {})
        missing_reauth = await self.client.post(
            "/api/subscriptions/lifecycle/run", headers={"X-Confirm-Token": token}
        )
        self.assertEqual(missing_reauth.status_code, 403, missing_reauth.text)
        self.assertEqual(missing_reauth.json().get("error"), "reauth_required")
        self.lifecycle_run.assert_not_awaited()
        self.assertFalse([e for e in self._events() if e["event"] == "write_confirmed"])

        token = await self._token("subscription_lifecycle_run", "subscriptions", {})
        bad_reauth = await self.client.post(
            "/api/subscriptions/lifecycle/run",
            headers={"X-Confirm-Token": token, "X-Reauth-Token": "bad-proof"},
        )
        self.assertEqual(bad_reauth.status_code, 403, bad_reauth.text)
        self.assertEqual(bad_reauth.json().get("error"), "reauth_invalid")
        self.lifecycle_run.assert_not_awaited()

        wrong_password = await self.client.post(
            "/api/auth/reauth",
            json={"purpose": "subscription_lifecycle", "password": "wrong-password"},
        )
        self.assertEqual(wrong_password.status_code, 401, wrong_password.text)
        self.lifecycle_run.assert_not_awaited()

        proof = await self.client.post(
            "/api/auth/reauth",
            json={"purpose": "subscription_lifecycle", "password": PASSWORD},
        )
        self.assertEqual(proof.status_code, 200, proof.text)
        token = await self._token("subscription_lifecycle_run", "subscriptions", {})
        done = await self.client.post(
            "/api/subscriptions/lifecycle/run",
            headers={
                "X-Confirm-Token": token,
                "X-Reauth-Token": proof.json()["reauth_token"],
            },
        )
        self.assertEqual(done.status_code, 200, done.text)
        self.lifecycle_run.assert_awaited_once()

        reset_params = {"admin_password": PASSWORD, "new_password": NEW_PASSWORD}
        token = await self._token("account_reset_password", self.bob_id, reset_params)
        wrong_admin = await self.client.post(
            f"/api/auth/accounts/{self.bob_id}/reset-password",
            json={"admin_password": "wrong-admin-password", "new_password": NEW_PASSWORD},
            headers={"X-Confirm-Token": token},
        )
        self.assertEqual(wrong_admin.status_code, 403, wrong_admin.text)
        self.assertEqual(wrong_admin.json().get("error"), "admin_password_invalid")
        self.assertTrue(self.store.verify_account_password(self.bob_id, PASSWORD))

        token = await self._token("account_reset_password", self.bob_id, reset_params)
        reset = await self.client.post(
            f"/api/auth/accounts/{self.bob_id}/reset-password",
            json=reset_params,
            headers={"X-Confirm-Token": token},
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertTrue(self.store.verify_account_password(self.bob_id, NEW_PASSWORD))
        self.assertGreater(self._count(self.admin, "admin_auth_events"), before_auth)

    async def test_ac3_write_confirmed_audit_queryable_and_secret_free(self):
        token = await self._token("alert_channel_upsert", "ops-webhook", CHANNEL_BODY)
        response = await self.client.post(
            "/api/alerts/channels",
            json=CHANNEL_BODY,
            headers={"X-Confirm-Token": token, "User-Agent": "confirm-audit/1.0"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        events = self._events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["method"], "alert_channel_upsert")
        self.assertEqual(event["result"], "success")
        self.assertEqual(event["actor_id"], self.root_id)
        self.assertTrue(event["source_ip"])
        self.assertEqual(event["user_agent"], "confirm-audit/1.0")
        detail = event["detail"]
        self.assertEqual(detail["kind"], "alert_channel_upsert")
        self.assertEqual(detail["target"], "ops-webhook")
        for key in ("what", "model_groups", "reload"):
            self.assertTrue(detail[key], f"审计三项快照缺失 {key}: {detail}")
        self.assertIn("execution_ref", detail)
        self.assertIn("reload_ok", detail)
        self.assertNotIn(token, json.dumps(detail, ensure_ascii=False))

        reset_params = {"admin_password": PASSWORD, "new_password": NEW_PASSWORD}
        reset_token = await self._token("account_reset_password", self.bob_id, reset_params)
        reset = await self.client.post(
            f"/api/auth/accounts/{self.bob_id}/reset-password",
            json=reset_params,
            headers={"X-Confirm-Token": reset_token},
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        all_auth_events = self._events_any()
        dumped = json.dumps(all_auth_events, ensure_ascii=False)
        self.assertNotIn(PASSWORD, dumped, "审计不得记录管理员口令")
        self.assertNotIn(NEW_PASSWORD, dumped, "审计不得记录新口令")
        self.assertNotIn(reset_token, dumped, "审计不得记录确认令牌")
        reset_events = [e for e in self._events() if e.get("method") == "account_reset_password"]
        self.assertTrue(reset_events, "账号重置密码确认后应写 write_confirmed 审计")
        self.assertEqual(reset_events[-1]["detail"]["target"], self.bob_id)

        events_api = await self.client.get("/api/auth/events?event=write_confirmed")
        self.assertEqual(events_api.status_code, 200, events_api.text)
        listed = events_api.json()["events"]
        self.assertTrue(any(item.get("event") == "write_confirmed" for item in listed), listed)

        changes = await self.client.get("/api/changes?limit=50")
        self.assertEqual(changes.status_code, 200, changes.text)
        rows = changes.json()["changes"]
        projected = [
            row for row in rows
            if row.get("source") == "admin_auth_events"
            and "alert_channel_upsert" in json.dumps(row, ensure_ascii=False)
        ]
        self.assertTrue(projected, f"变更记录应合并确认审计投影: {rows}")

        ops_idx = self._make_account("opsview", "ops")
        self.roles[ops_idx] = "ops"
        self.current_ctx = {
            "account_id": ops_idx, "login_name": "opsview", "display_name": "Ops",
            "kind": "internal", "session_id": "sess-ops", "must_change_password": False,
        }
        ops_changes = await self.client.get("/api/changes?limit=50")
        self.assertEqual(ops_changes.status_code, 200, ops_changes.text)
        ops_rows = ops_changes.json()["changes"]
        self.assertTrue(
            any(
                row.get("source") == "admin_auth_events"
                and "alert_channel_upsert" in json.dumps(row, ensure_ascii=False)
                for row in ops_rows
            ),
            "部分审计角色应能看到配置类确认审计",
        )
        self.assertFalse(
            any(
                row.get("source") == "admin_auth_events"
                and "account_reset_password" in json.dumps(row, ensure_ascii=False)
                for row in ops_rows
            ),
            "部分审计角色不应看到权限类确认审计",
        )

    def _events_any(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM admin_auth_events ORDER BY id").fetchall()
        finally:
            conn.close()
        items = []
        for row in rows:
            item = dict(row)
            if item.get("detail"):
                try:
                    item["detail"] = json.loads(item["detail"])
                except ValueError:
                    pass
            items.append(item)
        return items

    # ── 历史守卫（实现前已通过，变异验证见测试方案） ──────────

    async def test_historical_plan_sensitive_apply_requires_reauth(self):
        self.run_admin.return_value = (
            0, {"ok": True, "changes": [{"op": "key.revoke", "id": "k1"}],
                "reload_required": False}, None, None
        )
        plan = await self.client.post(
            "/api/change/plan", json={"ops": [{"op": "key.revoke", "id": "k1"}], "reason": "吊销"}
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json().get("change_token")
        self.assertTrue(token)
        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json().get("error"), "reauth_required")

        bad = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": "bad"},
        )
        self.assertEqual(bad.status_code, 403, bad.text)
        self.assertEqual(bad.json().get("error"), "reauth_invalid")

        proof = self.store.issue_reauth_token(
            self.root_id, "sess-root", main.REAUTH_SCOPE,
            main._change_context(token), main.REAUTH_TTL_SECONDS,
        )
        ok = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": proof["token"]},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["exit_code"], 0)

    async def test_historical_independent_route_permission_checked_before_confirm(self):
        self.current_ctx = self.viewer_ctx
        response = await self.client.post("/api/alerts/channels", json=CHANNEL_BODY)
        self.assertEqual(response.status_code, 403, response.text)
        body = response.json()
        self.assertEqual(body.get("error"), "forbidden")
        self.assertEqual(body.get("action"), "alert.write")
        self.assertEqual(self._count(self.admin, "notification_channels"), 0)
        self.run_admin.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
