"""#119 接入方凭证变量名自动生成与更换上游密钥零回显单测。

覆盖 AC-1（对话/页面接入方表单不含手填凭证变量名、按编号自动生成、编辑保留库内值）、
AC-2（更换密钥密码框、预填零回显、计划响应与日志不含明文、取消不落库）、
AC-3（敏感操作二次验证、config.write 权限矩阵、对话工具与变更路由双线一致拒绝）。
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
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import write as chat_write
from server.chat.prefills import config_prefills as cp

PASSWORD = "StrongPassw0rd!"


class ProviderCredentialFormTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
                logo TEXT, logo_color TEXT, type TEXT, website TEXT, api_key_url TEXT,
                sort_order INTEGER, credential_hint TEXT, credential_fingerprint TEXT
            );
            INSERT INTO providers VALUES (
                'deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'logo.svg','#000','deepseek',
                'https://deepseek.com','https://platform.deepseek.com',1,'sk-…abcd','fp1'
            );
            INSERT INTO providers VALUES (
                'legacy','Legacy Provider','LEGACY_CUSTOM_API_KEY',1,'','','custom',
                '','',NULL,'sk-l…egacy','fp-legacy'
            );
            """
        )
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT, expires_at TEXT);
            """
        )
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.usage)
        conn.execute("CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.commit(); conn.close()

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def test_ac1_new_provider_form_omits_credential_ref_and_empty_id_returns_empty_form(self):
        empty = chat_write.propose("provider_upsert", {})
        self.assertTrue(empty.get("ok"), empty)
        fields = empty["form"]["fields"]
        names = [field["name"] for field in fields]
        self.assertNotIn("credential_ref", names)
        self.assertFalse(any("凭证变量名" in field["label"] for field in fields))
        self.assertEqual(empty["prefill"]["id"], "")
        self.assertEqual(empty["prefill"]["credential_ref"], "")
        self.assertEqual(empty["defaults"], {})
        self.assertEqual(empty["form"]["action"], "plan_provider_upsert")
        required_by_name = {field["name"]: field["required"] for field in fields}
        self.assertTrue(required_by_name["id"])
        self.assertTrue(required_by_name["name"])

        filled = chat_write.propose("provider_upsert", {"id": "chat-new-provider", "name": "对话新接入方"})
        self.assertTrue(filled.get("ok"), filled)
        self.assertNotIn("credential_ref", [field["name"] for field in filled["form"]["fields"]])
        self.assertEqual(filled["defaults"], {"credential_ref": "CHAT_NEW_PROVIDER_API_KEY"})
        self.assertEqual(filled["prefill"]["credential_ref"], "CHAT_NEW_PROVIDER_API_KEY")
        values = {field["name"]: field.get("value") for field in filled["form"]["fields"]}
        self.assertEqual(values["id"], "chat-new-provider")
        self.assertEqual(values["name"], "对话新接入方")

        blocks, diagnostics = chat_a2ui.blocks_for_tool("propose_provider_upsert", filled, "t0")
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Form")
        self.assertNotIn("credential_ref", [field["name"] for field in blocks[0]["fields"]])
        self.assertEqual(blocks[0]["defaults"], {"credential_ref": "CHAT_NEW_PROVIDER_API_KEY"})
        self.assertNotIn("凭证变量名", json.dumps(blocks, ensure_ascii=False))

    def test_ac1_edit_provider_keeps_existing_credential_ref_and_rule_examples(self):
        existing = chat_write.propose("provider_upsert", {"id": "deepseek"})
        self.assertTrue(existing.get("ok"), existing)
        fields = existing["form"]["fields"]
        self.assertNotIn("credential_ref", [field["name"] for field in fields])
        values = {field["name"]: field.get("value") for field in fields}
        self.assertEqual(values["id"], "deepseek")
        self.assertEqual(values["name"], "DeepSeek")
        self.assertEqual(values["enabled"], "true")
        self.assertEqual(existing["defaults"], {"credential_ref": "DEEPSEEK_API_KEY"})

        legacy = chat_write.propose("provider_upsert", {"id": "legacy"})
        self.assertTrue(legacy.get("ok"), legacy)
        self.assertEqual(legacy["defaults"], {"credential_ref": "LEGACY_CUSTOM_API_KEY"})
        self.assertNotEqual(legacy["defaults"]["credential_ref"], cp.derive_credential_ref("legacy"))

        self.assertEqual(cp.derive_credential_ref("deepseek"), "DEEPSEEK_API_KEY")
        self.assertEqual(cp.derive_credential_ref("mini-max"), "MINI_MAX_API_KEY")
        self.assertEqual(cp.derive_credential_ref("123-x"), "KEY_123_X_API_KEY")
        self.assertEqual(cp.derive_credential_ref("My.Provider-2"), "MY_PROVIDER_2_API_KEY")

    def test_ac2_set_secret_form_is_password_with_zero_echo_prefill(self):
        proposed = chat_write.propose("provider_set_secret", {"id": "deepseek"})
        self.assertTrue(proposed.get("ok"), proposed)
        fields = {field["name"]: field for field in proposed["form"]["fields"]}
        self.assertEqual(fields["secret"]["type"], "password")
        self.assertTrue(fields["secret"]["required"])
        self.assertEqual(fields["secret"].get("value"), "")
        self.assertEqual(fields["credential_hint"].get("value"), "sk-…abcd")
        self.assertEqual(fields["credential_fingerprint"].get("value"), "fp1")
        self.assertEqual(proposed["prefill"]["secret"], "")
        self.assertEqual(proposed["defaults"], {})
        self.assertNotIn("secret", proposed["defaults"])

        probe = "sk-unique-119-backend-form"
        echoed = chat_write.propose("provider_set_secret", {"id": "deepseek", "secret": probe})
        self.assertTrue(echoed.get("ok"), echoed)
        self.assertNotIn(probe, json.dumps(echoed, ensure_ascii=False))
        echoed_fields = {field["name"]: field for field in echoed["form"]["fields"]}
        self.assertEqual(echoed_fields["secret"].get("value"), "")

        blocks, diagnostics = chat_a2ui.blocks_for_tool("propose_provider_set_secret", echoed, "t0")
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Form")
        block_fields = {field["name"]: field for field in blocks[0]["fields"]}
        self.assertEqual(block_fields["secret"]["type"], "password")
        self.assertEqual(block_fields["secret"].get("value"), "")
        self.assertNotIn(probe, json.dumps(blocks, ensure_ascii=False))

        self.assertTrue(any("必填" in item for item in chat_write.validate_values("provider_set_secret", {"id": "deepseek", "secret": ""})))
        self.assertEqual(
            chat_write.validate_values("provider_set_secret", {"id": "deepseek", "secret": "sk-valid-119"}),
            [],
        )

    def test_ac3_set_secret_permission_matrix_sensitive_op_and_chat_tool_guard(self):
        self.assertEqual(main._sensitive_ops([{"op": "provider.set_secret", "id": "deepseek"}]), ["provider.set_secret"])
        self.assertEqual(main._sensitive_ops([{"op": "provider.upsert", "id": "deepseek"}]), [])

        for name in ("provider_upsert", "provider_set_secret"):
            self.assertEqual(perm.WRITE_KIND_ACTIONS[name], "config.write")
            self.assertEqual(perm.tool_action("propose_" + name), "config.write")
        self.assertEqual(perm.action_for_op("provider.set_secret"), "config.write")
        self.assertEqual(perm.action_for_op("provider.upsert"), "config.write")

        for role in ("platform_admin", "ops"):
            self.assertTrue(perm.evaluate(role, "config.write").allowed, role)
        for role in ("cost_admin", "internal_readonly", "internal_member", "org_admin", "org_member", "machine"):
            self.assertFalse(perm.evaluate(role, "config.write").allowed, role)

        def schema_names(role: str) -> set[str]:
            return {item["function"]["name"] for item in chat_routes._tool_schemas(role)}

        for role in ("platform_admin", "ops"):
            names = schema_names(role)
            self.assertIn("propose_provider_upsert", names, role)
            self.assertIn("propose_provider_set_secret", names, role)
        for role in ("cost_admin", "internal_readonly"):
            names = schema_names(role)
            self.assertNotIn("propose_provider_upsert", names, role)
            self.assertNotIn("propose_provider_set_secret", names, role)

        for role in ("cost_admin", "internal_readonly"):
            for tool in ("propose_provider_upsert", "propose_provider_set_secret"):
                denied = chat_routes.run_tool(tool, {"id": "deepseek"}, role=role)
                self.assertFalse(denied.get("ok"), (role, tool))
                self.assertIn("权限", denied.get("error", ""), (role, tool))
        for role in ("platform_admin", "ops"):
            for tool in ("propose_provider_upsert", "propose_provider_set_secret"):
                allowed = chat_routes.run_tool(tool, {"id": "deepseek"}, role=role)
                self.assertTrue(allowed.get("ok"), (role, tool, allowed))


class ProviderCredentialRoutesTests(unittest.IsolatedAsyncioTestCase):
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
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
                credential_mode TEXT, credential_ciphertext TEXT,
                credential_hint TEXT, credential_fingerprint TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER
            );
            INSERT INTO providers VALUES (
                'deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'stored','cipher',
                'sk-…abcd','fp1'
            );
            INSERT INTO endpoints VALUES ('deepseek-m-alpha','deepseek','m-alpha',1);
            """
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);
            """
        )
        conn.commit(); conn.close()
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
        conn.commit(); conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-119",
        }
        self.role = "platform_admin"
        self.secret = "sk-unique-119-route-secret"
        self.run_calls: list[tuple[dict, bool]] = []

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
                            "credential_hint": "sk-u…cret",
                            "credential_fingerprint": "fp-119",
                        },
                    }
                ],
                "reload_required": True,
            }
            return 0, report, None, None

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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def test_ac2_set_secret_plan_response_only_has_hint_and_fingerprint(self):
        with self.assertLogs("agw.admin", level="INFO") as captured:
            response = await self.client.post(
                "/api/change/plan",
                json={
                    "ops": [{"op": "provider.set_secret", "id": "deepseek", "secret": self.secret}],
                    "reason": "更换上游密钥",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["provider.set_secret"])
        after = body["report"]["changes"][0]["after"]
        self.assertEqual(set(after), {"credential_hint", "credential_fingerprint"})
        self.assertEqual(after["credential_hint"], "sk-u…cret")
        self.assertNotIn(self.secret, response.text)
        self.assertNotIn("ops", body)
        logs = "\n".join(record.getMessage() for record in captured.records)
        self.assertNotIn(self.secret, logs)

        self.assertEqual(len(self.run_calls), 1)
        doc, plan_only = self.run_calls[0]
        self.assertTrue(plan_only)
        self.assertEqual(doc["ops"][0]["secret"], self.secret)
        token = body["change_token"]
        self.assertTrue(token)
        self.assertIn(token, main._plans)
        self.assertFalse(main._plans[token]["used"])

    async def test_ac3_set_secret_apply_requires_reauth_before_write_and_cancel_is_noop(self):
        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "provider.set_secret", "id": "deepseek", "secret": self.secret}]},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertEqual([call for call in self.run_calls if not call[1]], [])

        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["ops"], ["provider.set_secret"])
        self.assertEqual([call for call in self.run_calls if not call[1]], [])

        bad = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": "not-valid"}
        )
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(bad.json()["error"], "reauth_invalid")
        self.assertEqual([call for call in self.run_calls if not call[1]], [])

        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            main.REAUTH_TTL_SECONDS,
        )
        with self.assertLogs("agw.admin", level="INFO") as captured:
            applied = await self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
            )
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0)
        after = body["report"]["changes"][0]["after"]
        self.assertEqual(set(after), {"credential_hint", "credential_fingerprint"})
        self.assertNotIn(self.secret, applied.text)
        self.assertNotIn(self.secret, "\n".join(record.getMessage() for record in captured.records))
        self.assertEqual(len([call for call in self.run_calls if not call[1]]), 1)
        self.assertNotIn(token, main._plans)

    async def test_ac3_unprivileged_roles_cannot_plan_provider_writes(self):
        for role in ("internal_readonly", "cost_admin"):
            self.role = role
            for op in (
                {"op": "provider.set_secret", "id": "deepseek", "secret": self.secret},
                {"op": "provider.upsert", "id": "deepseek", "name": "DeepSeek", "credential_ref": "DEEPSEEK_API_KEY"},
            ):
                denied = await self.client.post("/api/change/plan", json={"ops": [op]})
                self.assertEqual(denied.status_code, 403, (role, op))
                self.assertEqual(denied.json()["error"], "forbidden", (role, op))
                self.assertEqual(denied.json()["action"], "config.write", (role, op))
        self.assertEqual(self.run_calls, [])

        self.role = "ops"
        allowed = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "provider.set_secret", "id": "deepseek", "secret": self.secret}]},
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(len(self.run_calls), 1)


if __name__ == "__main__":
    unittest.main()
