"""#203 整链路敏感哨兵零命中与两线换密钥管理面链路单测。

覆盖 AC-1：页面/ChatUI 换密钥计划与应用只回掩码与指纹、响应/日志/接入方列表/变更审计/对话日志
都不出现明文哨兵与可还原密文；应用经二次验证后自动重载；无权限被拒；取消/未验证零变更。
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
from server.auth.store import AuthStore
from server.chat import logs as chat_logs

PASSWORD = "StrongPassw0rd!"
SENTINEL = "sk-203-sentinel-9f3a7c2b1d4e6f80"
CIPHERTEXT_SENTINEL = (
    "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    "a1b2c3d4e5f60718293a4b5c6d7e8f90"
)
HINT = "sk-2…6f80"
FINGERPRINT = "9f3a7c2b1d4e"


class ProviderSecretChainTests(unittest.IsolatedAsyncioTestCase):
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
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = account["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            f"""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
                credential_mode TEXT, credential_ciphertext TEXT,
                credential_hint TEXT, credential_fingerprint TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER
            );
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT,
                reason TEXT, result TEXT, ops_json TEXT, category TEXT, scope TEXT,
                detail TEXT, changes_json TEXT
            );
            INSERT INTO providers VALUES (
                'deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'stored','{CIPHERTEXT_SENTINEL}',
                '{HINT}','{FINGERPRINT}'
            );
            INSERT INTO endpoints VALUES ('deepseek-m-alpha','deepseek','m-alpha',1);
            INSERT INTO admin_changes VALUES (
                'c_secret_audit_203','2026-12-31T03:00:00Z','root','127.0.0.1',
                '更换上游密钥','applied',
                '[{{"op":"provider.set_secret","id":"deepseek"}}]',
                'config','', '更换上游密钥',
                '[{{"op":"provider.set_secret","id":"deepseek","diff":{{"credential_hint":[null,"{HINT}"],"credential_fingerprint":[null,"{FINGERPRINT}"]}}}}]'
            );
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT
            );
            """
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-203",
        }
        self.role = "platform_admin"
        self.run_calls: list[tuple[dict, bool]] = []
        self.reload_mock = mock.AsyncMock()

        async def fake_run_admin(doc, plan_only):
            self.run_calls.append((json.loads(json.dumps(doc)), plan_only))
            report = {
                "ok": True,
                "changes": [
                    {
                        "op": "provider.set_secret",
                        "id": "deepseek",
                        "secret": None,
                        "before": None,
                        "after": {
                            "credential_hint": HINT,
                            "credential_fingerprint": FINGERPRINT,
                        },
                    }
                ],
                "reload_required": True,
            }
            return 0, report, None, None

        async def fake_gateway_reload():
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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.reload_mock),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def test_ac1_secret_change_plan_apply_chain_contains_no_sentinel(self):
        with self.assertLogs("agw.admin", level="INFO") as captured:
            plan = await self.client.post(
                "/api/change/plan",
                json={
                    "ops": [{"op": "provider.set_secret", "id": "deepseek", "secret": SENTINEL}],
                    "reason": "更换上游密钥",
                },
            )
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["reauth"]["required"])
        self.assertEqual(plan_body["reauth"]["ops"], ["provider.set_secret"])
        self.assertTrue(plan_body["report"]["reload_required"])
        after = plan_body["report"]["changes"][0]["after"]
        self.assertEqual(set(after), {"credential_hint", "credential_fingerprint"})
        self.assertIsNone(plan_body["report"]["changes"][0].get("secret"))
        self.assertEqual(after["credential_hint"], HINT)
        self.assertEqual(after["credential_fingerprint"], FINGERPRINT)
        self.assertNotIn(SENTINEL, plan.text)
        self.assertNotIn(CIPHERTEXT_SENTINEL, plan.text)
        token = plan_body["change_token"]
        self.assertTrue(token)
        self.assertEqual(len(self.run_calls), 1)
        self.assertTrue(self.run_calls[0][1])
        self.assertEqual(self.run_calls[0][0]["ops"][0]["secret"], SENTINEL)

        # 未二次验证或凭证不对：拒绝且不写库、不重载。
        for headers in ({}, {"X-Reauth-Token": "not-valid"}):
            denied = await self.client.post(
                "/api/change/apply", json={"change_token": token}, headers=headers
            )
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertNotIn(SENTINEL, denied.text)
            self.assertNotIn(SENTINEL, denied.json().get("detail", ""))
            self.assertTrue(denied.json()["error"].startswith("reauth_"))
        self.assertEqual([call for call in self.run_calls if not call[1]], [])
        self.assertEqual(self.reload_mock.await_count, 0)

        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            main.REAUTH_TTL_SECONDS,
        )
        with self.assertLogs("agw.admin", level="INFO") as captured_apply:
            applied = await self.client.post(
                "/api/change/apply",
                json={"change_token": token},
                headers={"X-Reauth-Token": issued["token"]},
            )
        self.assertEqual(applied.status_code, 200, applied.text)
        apply_body = applied.json()
        self.assertEqual(apply_body["exit_code"], 0)
        self.assertTrue(apply_body["reload"]["called"])
        self.assertTrue(apply_body["reload"]["ok"])
        self.assertEqual(self.reload_mock.await_count, 1)
        self.assertEqual(len([call for call in self.run_calls if not call[1]]), 1)
        self.assertEqual(self.run_calls[-1][0]["ops"][0]["secret"], SENTINEL)
        apply_after = apply_body["report"]["changes"][0]["after"]
        self.assertEqual(set(apply_after), {"credential_hint", "credential_fingerprint"})
        self.assertNotIn(SENTINEL, applied.text)
        self.assertNotIn(CIPHERTEXT_SENTINEL, applied.text)
        self.assertNotIn(token, main._plans)
        logs = "\n".join(record.getMessage() for record in captured.records + captured_apply.records)
        self.assertNotIn(SENTINEL, logs)
        self.assertNotIn(CIPHERTEXT_SENTINEL, logs)

    async def test_ac1_provider_list_changes_and_chat_logs_never_leak_sentinel_or_ciphertext(self):
        log_id = chat_logs.record_turn(
            self.admin,
            conversation_id="conv-203",
            account_id=self.root_id,
            role=self.role,
            user_message="把 deepseek 的密钥换成 " + SENTINEL,
            answer="已交给网关加密存库 " + HINT,
            tool_calls=[
                {
                    "name": "propose_provider_set_secret",
                    "args": {"id": "deepseek", "secret": SENTINEL},
                    "ok": True,
                    "result": {"ok": True, "credential_hint": HINT, "credential_fingerprint": FINGERPRINT},
                }
            ],
            diagnostics=["Bearer " + SENTINEL, "已跳过：环境变量没设"],
            model="deepseek-flash",
            status="ok",
            error="secret=" + SENTINEL,
        )
        self.assertIsInstance(log_id, int)

        providers = await self.client.get("/api/providers")
        self.assertEqual(providers.status_code, 200, providers.text)
        provider_rows = providers.json()["providers"]
        self.assertEqual(len(provider_rows), 1)
        self.assertEqual(provider_rows[0]["credential_hint"], HINT)
        self.assertEqual(provider_rows[0]["credential_fingerprint"], FINGERPRINT)
        self.assertNotIn("credential_ciphertext", provider_rows[0])
        self.assertNotIn(SENTINEL, providers.text)
        self.assertNotIn(CIPHERTEXT_SENTINEL, providers.text)

        changes = await self.client.get("/api/changes?limit=50")
        self.assertEqual(changes.status_code, 200, changes.text)
        rows = changes.json()["changes"]
        secret_rows = [row for row in rows if row.get("change_id") == "c_secret_audit_203"]
        self.assertEqual(len(secret_rows), 1, changes.text)
        self.assertNotIn("secret", secret_rows[0]["ops"][0])
        self.assertNotIn(SENTINEL, changes.text)
        self.assertNotIn(CIPHERTEXT_SENTINEL, changes.text)
        self.assertIn(HINT, changes.text)
        self.assertIn(FINGERPRINT, changes.text)

        logs = await self.client.get("/api/chat/logs", params={"conversation_id": "conv-203"})
        self.assertEqual(logs.status_code, 200, logs.text)
        self.assertTrue(logs.json()["redacted"])
        turn = logs.json()["turns"][0]
        self.assertEqual(turn["tool_calls"][0]["args"]["secret"], "[已脱敏]")
        self.assertEqual(turn["tool_calls"][0]["result"]["credential_hint"], HINT)
        self.assertNotIn(SENTINEL, logs.text)
        self.assertNotIn(CIPHERTEXT_SENTINEL, logs.text)
        self.assertEqual(logs.text.count("[已脱敏]") >= 2, True)

        # 直接查库再确认一遍：对话日志落库时已经脱敏，不是只在接口出口遮一层。
        import sqlite3 as _sqlite3

        conn = _sqlite3.connect(self.admin)
        try:
            raw = conn.execute(
                "SELECT user_message, answer, tool_calls_json, diagnostics_json, error "
                "FROM chat_turn_logs WHERE id = ?",
                (log_id,),
            ).fetchone()
        finally:
            conn.close()
        blob = " ".join(str(item) for item in raw)
        self.assertNotIn(SENTINEL, blob)
        self.assertNotIn(CIPHERTEXT_SENTINEL, blob)

    async def test_ac1_unprivileged_role_cannot_plan_or_apply_secret_change(self):
        self.role = "internal_readonly"
        denied = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "provider.set_secret", "id": "deepseek", "secret": SENTINEL}]},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["error"], "forbidden")
        self.assertEqual(denied.json()["action"], "config.write")
        self.assertNotIn(SENTINEL, denied.text)
        self.assertEqual(self.run_calls, [])
        self.assertEqual(self.reload_mock.await_count, 0)


if __name__ == "__main__":
    unittest.main()
