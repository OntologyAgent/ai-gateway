"""#352 MCP 桥接安全与治理配置管理面单测。

覆盖：GET /api/mcp-policy 读取（策略、默认值、凭证元数据零明文零密文、权限与老库降级）；
mcp.policy 走 setting.upsert 的计划/权限/形状预检；mcp_credential.set 敏感二次验证与
mcp_credential.remove 普通 config.write；对话读工具与三项写表单、list_circuits 的 MCP 熔断快照；
用量事件列表/按请求明细的 mcp 计数、范围隔离、老库按空值返回、费用估算输入不变。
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
from server.auth.permissions import READ_TOOL_ACTIONS, WRITE_KIND_ACTIONS, PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!"
WRONG_PASSWORD = "StrongPassw0rd!-wrong"
SECRET_SENTINEL = "SENTINEL-MCP-SECRET-352"
CIPHERTEXT_SENTINEL = "CIPHERTEXT-SENTINEL-352"

EXISTING_SENSITIVE_OPS = (
    "key.create", "key.revoke", "key.set_expiry", "key.block", "key.unblock", "key.delete",
    "org.delete", "user.delete", "team.delete", "project.delete", "provider.set_secret",
    "price.publish", "price_rule.publish", "provider_fee.publish", "credit_pack.publish",
    "credit_ledger.append", "billing_plan.publish", "billing_plan_holding.upsert",
    "model_alias.upsert", "endpoint_price_binding.upsert", "endpoint_price_binding.remove",
    "subscription_cost.record",
)


def _now_iso() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _find_dicts(value, predicate):
    """递归找出所有满足 predicate 的 dict。"""
    found = []
    if isinstance(value, dict):
        if predicate(value):
            found.append(value)
        for item in value.values():
            found.extend(_find_dicts(item, predicate))
    elif isinstance(value, list):
        for item in value:
            found.extend(_find_dicts(item, predicate))
    return found


class McpGovernanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.old_usage = root / "usage-old.db"

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root_acc, invite = self.store.create_account(
            "root", "internal", "Root", created_by="bootstrap"
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        reader_acc, reader_invite = self.store.create_account(
            "reader", "internal", "Reader", created_by=self.root_id
        )
        self.store.accept_invite(reader_invite["token"], PASSWORD)
        self.reader_id = reader_acc["id"]
        self.perm.set_role(self.reader_id, "internal_readonly", updated_by="test")

        policy = {
            "allowed_origins": ["mcp.example.test"],
            "max_tool_rounds": 6,
            "request_timeout_ms": 4000,
            "max_retries": 2,
            "failure_threshold": 3,
            "open_cooldown_ms": 1500,
            "half_open_successes": 2,
            "half_open_permits": 1,
        }
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE mcp_credentials (
                origin TEXT PRIMARY KEY, ciphertext TEXT NOT NULL,
                fingerprint TEXT NOT NULL, hint TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER);
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                model_kind TEXT, priority INTEGER, enabled INTEGER
            );
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT,
                source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL,
                ops_json TEXT NOT NULL DEFAULT '[]', category TEXT NOT NULL DEFAULT 'config',
                scope TEXT, detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
            );
            INSERT INTO providers VALUES ('p1', 'Provider One', 1);
            INSERT INTO endpoints VALUES ('e1', 'p1', 'm-alpha', 'openai_chat', 'chat', 10, 1);
            """
        )
        conn.execute("INSERT INTO settings VALUES ('mcp.policy', ?)", (json.dumps(policy),))
        conn.execute(
            "INSERT INTO mcp_credentials VALUES (?, ?, ?, ?, ?)",
            ("mcp.example.test", CIPHERTEXT_SENTINEL, "fp-352", "sk-…cdef", "2026-12-30T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO admin_changes (change_id, ts, actor, source_ip, reason, result, ops_json, category, scope, detail, changes_json) "
            "VALUES ('c-cred-1', '2026-12-30T00:00:00Z', 'root', '127.0.0.1', '设置 MCP 凭证', 'applied', "
            "'[{\"op\":\"mcp_credential.set\",\"origin\":\"mcp.example.test\"}]', 'config', NULL, "
            "'MCP 凭证变更', '[{\"op\":\"mcp_credential.set\",\"id\":\"mcp.example.test\",\"after\":{\"hint\":\"sk-…cdef\",\"fingerprint\":\"fp-352\"}}]')"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER,
                user_id TEXT, organization_id TEXT
            );
            INSERT INTO organizations VALUES ('org-a', 't1', 'internal', 1, '研发');
            INSERT INTO organizations VALUES ('org-b', 't1', 'internal', 1, '外部');
            INSERT INTO virtual_keys VALUES ('k1', 't1', 'h1', 1, 'u1', 'org-a');
            INSERT INTO virtual_keys VALUES ('k2', 't1', 'h2', 1, 'u2', 'org-b');
            """
        )
        conn.commit()
        conn.close()

        stmt = """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE usage_daily (
                day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL,
                project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
                model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL,
                status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
                rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
                cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
                PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
            );
            CREATE TABLE usage_events (
                request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
                virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
                project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
                tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
                status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER
            );
        """
        conn = sqlite3.connect(self.usage)
        conn.executescript(stmt)
        conn.execute("ALTER TABLE usage_events ADD COLUMN mcp_tool_calls INTEGER")
        conn.execute("ALTER TABLE usage_events ADD COLUMN mcp_rounds INTEGER")
        conn.executescript(
            """
            CREATE TABLE mcp_tool_calls (
                request_id TEXT NOT NULL, call_index INTEGER NOT NULL, round INTEGER NOT NULL,
                server_name TEXT NOT NULL, tool_name TEXT NOT NULL, outcome TEXT NOT NULL,
                duration_ms INTEGER NOT NULL, PRIMARY KEY (request_id, call_index)
            );
            """
        )
        now = _now_iso()
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, mcp_tool_calls, mcp_rounds) "
            "VALUES ('req-bridge-1', ?, 't1', 'k1', 'person', 'u1', 'org-a', 'internal', 'm-alpha', 'e1', 200, 20, 8, 0, 'captured', 120, 2, 3)",
            (now,),
        )
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, mcp_tool_calls, mcp_rounds) "
            "VALUES ('req-failed-2', ?, 't1', 'k2', 'person', 'u2', 'org-b', 'internal', 'm-alpha', 'e1', 504, 0, 0, 0, 'captured', 300, 0, 1)",
            (now,),
        )
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, mcp_tool_calls, mcp_rounds) "
            "VALUES ('req-plain-3', ?, 't1', 'k1', 'person', 'u1', 'org-a', 'internal', 'm-alpha', 'e1', 200, 10, 4, 0, 'captured', 50, NULL, NULL)",
            (now,),
        )
        conn.execute(
            "INSERT INTO mcp_tool_calls VALUES ('req-bridge-1', 0, 1, 'srv', 'weather', 'ok', 42)"
        )
        conn.execute(
            "INSERT INTO mcp_tool_calls VALUES ('req-bridge-1', 1, 2, 'srv', 'search', 'timeout', 1500)"
        )
        conn.commit()
        conn.close()

        # 老用量库：没有 mcp 两列与明细表。
        conn = sqlite3.connect(self.old_usage)
        conn.executescript(stmt)
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms) "
            "VALUES ('req-old-1', ?, 't1', 'k1', 'person', 'u1', 'org-a', 'internal', 'm-alpha', 'e1', 200, 10, 4, 0, 'captured', 50)",
            (now,),
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
            "must_change_password": False,
        }
        self.role = "platform_admin"
        self.run_admin_calls: list[dict] = []
        self.reload_calls: list[str] = []
        self.forward_calls: list[tuple] = []

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append({"doc": doc, "plan_only": plan_only})
            ops = doc.get("ops") or []
            changes = []
            for op in ops:
                if not isinstance(op, dict):
                    continue
                name = str(op.get("op") or "")
                after: dict = {}
                if name == "mcp_credential.set":
                    after = {"hint": "sk-…cdef", "fingerprint": "fp-352"}
                elif name == "setting.upsert":
                    after = {"value": "normalized"}
                changes.append({"op": name, "id": op.get("origin") or op.get("key") or "", "after": after})
            report = {"ok": True, "changes": changes, "reload_required": True}
            return 0, report, None, None

        async def fake_reload():
            self.reload_calls.append("reload")
            return {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

        async def fake_forward(request, path, method, body=None, timeout=10.0):
            self.forward_calls.append((method, path))
            return main.JSONResponse({"ok": True, "path": path, "method": method})

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
            mock.patch.object(main, "GATEWAY_BIN", ""),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_forward", side_effect=fake_forward),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(60, 10, 300)),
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

    def _set_role(self, role: str, account_id: str | None = None) -> None:
        self.role = role
        if account_id is not None:
            self.ctx = {**self.ctx, "account_id": account_id}

    # ── AC-1：读取与策略写入 ────────────────────────────────────────────────

    async def test_ac1_mcp_policy_read_route_returns_policy_defaults_and_metadata_without_secrets(self):
        response = await self.client.get("/api/mcp-policy")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        raw = response.text
        self.assertNotIn(CIPHERTEXT_SENTINEL, raw, "读取接口不得返回密文")
        self.assertNotIn("ciphertext", raw, "读取接口不应暴露密文字段")
        self.assertFalse(
            _find_dicts(body, lambda item: SECRET_SENTINEL in json.dumps(item)),
            "读取接口不得返回明文",
        )

        policy = _find_dicts(
            body,
            lambda item: isinstance(item.get("allowed_origins"), list)
            and "mcp.example.test" in item["allowed_origins"],
        )
        self.assertTrue(policy, "应返回当前 mcp.policy 策略: " + raw)
        self.assertEqual(policy[0].get("max_tool_rounds"), 6, raw)
        self.assertEqual(policy[0].get("request_timeout_ms"), 4000, raw)
        self.assertEqual(policy[0].get("max_retries"), 2, raw)
        self.assertEqual(policy[0].get("failure_threshold"), 3, raw)
        self.assertEqual(policy[0].get("open_cooldown_ms"), 1500, raw)
        self.assertEqual(policy[0].get("half_open_successes"), 2, raw)
        self.assertEqual(policy[0].get("half_open_permits"), 1, raw)

        defaults = _find_dicts(
            body,
            lambda item: item.get("max_tool_rounds") == 8
            and item.get("request_timeout_ms") == 15000
            and item.get("max_retries") == 1
            and item.get("failure_threshold") == 5
            and item.get("open_cooldown_ms") == 30000
            and item.get("half_open_successes") == 2
            and item.get("half_open_permits") == 1,
        )
        self.assertTrue(defaults, "应返回 mcp.policy 默认值: " + raw)

        credentials = _find_dicts(
            body,
            lambda item: item.get("origin") == "mcp.example.test" and item.get("fingerprint") == "fp-352",
        )
        self.assertTrue(credentials, "应返回凭证元数据（来源/指纹）: " + raw)
        entry = credentials[0]
        self.assertEqual(entry.get("hint"), "sk-…cdef")
        self.assertEqual(entry.get("updated_at"), "2026-12-30T00:00:00Z")
        self.assertTrue(entry.get("configured") is True or entry.get("configured") in (1, "true"), entry)

        # 老库或空库：缺 mcp_credentials 表按空凭据返回；缺 mcp.policy 按默认值返回。
        conn = sqlite3.connect(self.registry)
        conn.execute("DROP TABLE mcp_credentials")
        conn.execute("DELETE FROM settings WHERE key = 'mcp.policy'")
        conn.commit()
        conn.close()
        fallback = await self.client.get("/api/mcp-policy")
        self.assertEqual(fallback.status_code, 200, fallback.text)
        fallback_body = fallback.json()
        self.assertFalse(
            _find_dicts(
                fallback_body,
                lambda item: item.get("origin") == "mcp.example.test",
            ),
            "缺表时不应编造凭证元数据: " + fallback.text,
        )
        self.assertTrue(
            _find_dicts(
                fallback_body,
                lambda item: item.get("max_tool_rounds") == 8 and item.get("request_timeout_ms") == 15000,
            ),
            "缺策略时仍应返回默认值: " + fallback.text,
        )

    async def test_ac1_mcp_policy_read_permission_requires_config_read(self):
        self._set_role("internal_member", "reader")
        denied = await self.client.get("/api/mcp-policy")
        self.assertEqual(denied.status_code, 403, denied.text)
        self._set_role("internal_readonly", "reader")
        allowed = await self.client.get("/api/mcp-policy")
        self.assertEqual(allowed.status_code, 200, allowed.text)

    async def test_ac1_mcp_policy_plan_permission_and_shape_precheck(self):
        valid = {
            "op": "setting.upsert",
            "key": "mcp.policy",
            "value": json.dumps({"allowed_origins": ["mcp.example.test"], "max_tool_rounds": 4}),
        }
        response = await self.client.post(
            "/api/change/plan", json={"ops": [valid], "reason": "配置 MCP 允许来源"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body.get("change_token"), body)
        self.assertFalse(body["reauth"]["required"], "mcp.policy 不走敏感二次验证: " + response.text)
        self.assertTrue(
            any(call["plan_only"] for call in self.run_admin_calls),
            "mcp.policy 计划应交给网关二进制 admin apply 预览",
        )

        calls_before = len(self.run_admin_calls)
        invalid = {
            "op": "setting.upsert",
            "key": "mcp.policy",
            "value": json.dumps({"allowed_origins": ["https://mcp.example.test"], "unknown_field": 1}),
        }
        rejected = await self.client.post(
            "/api/change/plan", json={"ops": [invalid], "reason": "非法策略"}
        )
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(rejected.json().get("error"), "change_document_rejected", rejected.text)
        self.assertEqual(
            len(self.run_admin_calls),
            calls_before,
            "管理面预检应在调用网关二进制前拒绝非法 mcp.policy",
        )

        self._set_role("internal_readonly", "reader")
        denied = await self.client.post(
            "/api/change/plan", json={"ops": [valid], "reason": "只读角色"}
        )
        self.assertEqual(denied.status_code, 403, denied.text)

    # ── AC-2：凭证二次验证、权限与零回显 ────────────────────────────────────

    async def test_ac2_credential_set_is_sensitive_and_remove_requires_only_config_write(self):
        self.assertEqual(
            main._sensitive_ops([{"op": "mcp_credential.set", "origin": "mcp.example.test"}]),
            ["mcp_credential.set"],
        )
        self.assertEqual(
            main._sensitive_ops([{"op": "mcp_credential.remove", "origin": "mcp.example.test"}]),
            [],
            "删除凭证不需要二次验证",
        )
        self.assertEqual(
            main._sensitive_ops(
                [{"op": "setting.upsert", "key": "mcp.policy", "value": "{}"}]
            ),
            [],
        )

        set_op = {
            "op": "mcp_credential.set",
            "origin": "mcp.example.test",
            "secret": SECRET_SENTINEL,
        }
        plan = await self.client.post(
            "/api/change/plan", json={"ops": [set_op], "reason": "保存 MCP 凭证"}
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["reauth"]["required"], plan.text)
        self.assertEqual(plan_body["reauth"]["ops"], ["mcp_credential.set"], plan.text)
        self.assertNotIn(SECRET_SENTINEL, plan.text, "计划响应不得回显凭证明文")
        token = plan_body["change_token"]
        self.assertTrue(token)

        applies_before = [c for c in self.run_admin_calls if not c["plan_only"]]
        self.assertEqual(applies_before, [], "计划阶段不得应用")

        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required", missing.text)
        self.assertEqual(
            [c for c in self.run_admin_calls if not c["plan_only"]], [], "未二次验证不得落库"
        )
        self.assertEqual(self.reload_calls, [], "未二次验证不得重载")

        wrong = await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": WRONG_PASSWORD}
        )
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertNotIn(WRONG_PASSWORD, wrong.text)

        forged = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": "forged-reauth-token"},
        )
        self.assertEqual(forged.status_code, 403, forged.text)
        self.assertEqual(forged.json()["error"], "reauth_invalid", forged.text)
        self.assertEqual(
            [c for c in self.run_admin_calls if not c["plan_only"]], [], "伪造凭证不得落库"
        )

        issued = await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
        )
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        self.assertNotIn(PASSWORD, issued.text)
        self.assertNotIn(SECRET_SENTINEL, issued.text)

        applied = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": proof},
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0, applied.text)
        self.assertNotIn(SECRET_SENTINEL, applied.text, "应用响应不得回显凭证明文")
        self.assertNotIn(CIPHERTEXT_SENTINEL, applied.text, "应用响应不得回显密文")
        self.assertNotIn(proof, applied.text)
        applies_after = [c for c in self.run_admin_calls if not c["plan_only"]]
        self.assertEqual(len(applies_after), 1, "正确二次验证后只应用一次")
        self.assertEqual(self.reload_calls, ["reload"], "落库后按计划重载")

        replay = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": proof},
        )
        self.assertEqual(replay.status_code, 422, "同一计划不可重复应用: " + replay.text)
        self.assertEqual(
            len([c for c in self.run_admin_calls if not c["plan_only"]]), 1, "重放不得再次落库"
        )

        remove_op = {"op": "mcp_credential.remove", "origin": "mcp.example.test"}
        remove_plan = await self.client.post(
            "/api/change/plan", json={"ops": [remove_op], "reason": "删除 MCP 凭证"}
        )
        self.assertEqual(remove_plan.status_code, 200, remove_plan.text)
        self.assertFalse(remove_plan.json()["reauth"]["required"], remove_plan.text)
        remove_token = remove_plan.json()["change_token"]
        removed = await self.client.post("/api/change/apply", json={"change_token": remove_token})
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json()["exit_code"], 0, removed.text)

        self._set_role("internal_readonly", "reader")
        denied = await self.client.post(
            "/api/change/plan", json={"ops": [remove_op], "reason": "只读角色"}
        )
        self.assertEqual(denied.status_code, 403, denied.text)

    async def test_ac2_chat_forms_read_tool_and_circuits_share_contract(self):
        for kind in ("mcp_policy_update", "mcp_credential_set", "mcp_credential_remove"):
            self.assertEqual(
                WRITE_KIND_ACTIONS.get(kind),
                "config.write",
                f"{kind} 应映射 config.write",
            )

        policy_form = chat_write.propose("mcp_policy_update", {})
        self.assertTrue(policy_form.get("ok"), policy_form)
        field_names = [field["name"] for field in policy_form["form"]["fields"]]
        for expected in (
            "allowed_origins",
            "max_tool_rounds",
            "request_timeout_ms",
            "max_retries",
            "failure_threshold",
            "open_cooldown_ms",
            "half_open_successes",
            "half_open_permits",
        ):
            self.assertIn(expected, field_names, policy_form)
        self.assertNotIn(CIPHERTEXT_SENTINEL, json.dumps(policy_form, ensure_ascii=False))
        self.assertIn("mcp.example.test", json.dumps(policy_form, ensure_ascii=False))

        self.assertTrue(
            chat_write.validate_values(
                "mcp_policy_update",
                {
                    "allowed_origins": "https://bad.example.test",
                    "max_tool_rounds": "8",
                    "request_timeout_ms": "15000",
                    "max_retries": "1",
                    "failure_threshold": "5",
                    "open_cooldown_ms": "30000",
                    "half_open_successes": "2",
                    "half_open_permits": "1",
                },
            ),
            "非法来源应被表单校验拒绝",
        )
        self.assertEqual(
            chat_write.validate_values(
                "mcp_policy_update",
                {
                    "allowed_origins": "mcp.example.test\n127.0.0.1:8443",
                    "max_tool_rounds": "8",
                    "request_timeout_ms": "15000",
                    "max_retries": "1",
                    "failure_threshold": "5",
                    "open_cooldown_ms": "30000",
                    "half_open_successes": "2",
                    "half_open_permits": "1",
                },
            ),
            [],
            "合法策略表单值应通过校验",
        )

        credential_form = chat_write.propose(
            "mcp_credential_set", {"origin": "mcp.example.test"}
        )
        self.assertTrue(credential_form.get("ok"), credential_form)
        fields = {field["name"]: field for field in credential_form["form"]["fields"]}
        self.assertIn("secret", fields, credential_form)
        self.assertEqual(fields["secret"].get("type"), "password")
        self.assertEqual(fields["secret"].get("value"), "")
        self.assertEqual(credential_form.get("prefill", {}).get("secret"), "")
        dumped = json.dumps(credential_form, ensure_ascii=False)
        self.assertNotIn(CIPHERTEXT_SENTINEL, dumped, "表单预填不得带密文")
        self.assertIn("fp-352", dumped, "表单预填应带指纹元数据")
        self.assertTrue(
            chat_write.validate_values("mcp_credential_set", {"origin": "mcp.example.test", "secret": ""}),
            "空密钥应被拒绝",
        )
        self.assertEqual(
            chat_write.validate_values(
                "mcp_credential_set", {"origin": "mcp.example.test", "secret": SECRET_SENTINEL}
            ),
            [],
        )
        echoed = chat_write.propose(
            "mcp_credential_set", {"origin": "mcp.example.test", "secret": SECRET_SENTINEL}
        )
        self.assertTrue(echoed.get("ok"), echoed)
        self.assertNotIn(SECRET_SENTINEL, json.dumps(echoed, ensure_ascii=False), "对话表单不得回显明文")

        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "propose_mcp_credential_set", echoed, "t0"
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Form")
        block_fields = {field["name"]: field for field in blocks[0]["fields"]}
        self.assertEqual(block_fields["secret"]["type"], "password")
        self.assertNotIn(SECRET_SENTINEL, json.dumps(blocks, ensure_ascii=False))

        remove_form = chat_write.propose(
            "mcp_credential_remove", {"origin": "mcp.example.test"}
        )
        self.assertTrue(remove_form.get("ok"), remove_form)

        # 对话读工具：config.read 权限，返回策略/默认值/凭证元数据，不含明文或密文。
        candidates = [
            tool
            for tool in chat_tools.READ_TOOLS
            if "mcp" in str(tool.get("name") or "").lower()
        ]
        self.assertTrue(candidates, "应新增返回 MCP 策略与凭证元数据的只读工具")
        for tool in candidates:
            self.assertEqual(
                READ_TOOL_ACTIONS.get(tool["name"]),
                "config.read",
                f"{tool['name']} 应映射 config.read",
            )
        results = [chat_tools.dispatch(tool["name"], {}, role="platform_admin") for tool in candidates]
        ok_results = [result for result in results if isinstance(result, dict) and result.get("ok")]
        self.assertTrue(ok_results, f"MCP 读工具应可执行: {results}")
        tool_dump = json.dumps(ok_results, ensure_ascii=False)
        self.assertNotIn(CIPHERTEXT_SENTINEL, tool_dump, "读工具不得返回密文")
        self.assertTrue(
            any("fp-352" in json.dumps(result, ensure_ascii=False) for result in ok_results),
            "读工具应返回凭证指纹元数据: " + tool_dump,
        )
        self.assertTrue(
            any("allowed_origins" in json.dumps(result, ensure_ascii=False) for result in ok_results)
            or any("max_tool_rounds" in json.dumps(result, ensure_ascii=False) for result in ok_results),
            "读工具应返回 MCP 策略或默认值: " + tool_dump,
        )

        # list_circuits 增补 MCP 熔断快照，原有 circuits/config 保留且只读。
        gateway_body = {
            "circuits": [
                {"key": "e1", "state": "closed", "consecutive_failures": 0, "loaded": True}
            ],
            "config": {
                "failure_threshold": 5,
                "open_cooldown_ms": 30000,
                "half_open_successes": 2,
                "half_open_permits": 1,
            },
            "mcp_circuits": [
                {
                    "key": "mcp.example.test",
                    "state": "open",
                    "consecutive_failures": 3,
                    "opened_at": "2026-12-30T00:00:00Z",
                    "open_until": "2026-12-30T00:00:30Z",
                }
            ],
            "mcp_config": {
                "failure_threshold": 3,
                "open_cooldown_ms": 30000,
                "half_open_successes": 2,
                "half_open_permits": 1,
            },
        }
        with mock.patch.object(chat_tools, "_gateway_json", return_value=(gateway_body, None)):
            circuits = chat_tools.tool_list_circuits({})
        self.assertTrue(circuits.get("ok"), circuits)
        self.assertEqual(len(circuits.get("circuits", [])), 1, "既有上游熔断列表保留")
        self.assertEqual(
            [item.get("key") for item in circuits.get("mcp_circuits", [])],
            ["mcp.example.test"],
            "对话 list_circuits 应返回 MCP 熔断快照: " + json.dumps(circuits),
        )
        mcp_configs = [
            item
            for item in _find_dicts(circuits, lambda value: value.get("failure_threshold") == 3)
        ]
        self.assertTrue(mcp_configs, "对话 list_circuits 应返回 MCP 熔断配置: " + json.dumps(circuits))

    # ── AC-5：用量、计费与审计读取 ──────────────────────────────────────────

    async def test_ac5_usage_events_and_by_request_include_mcp_counts_details_scope_and_legacy(self):
        events = await self.client.get("/api/usage/events?limit=20")
        self.assertEqual(events.status_code, 200, events.text)
        body = events.json()
        rows = {row["request_id"]: row for row in body["rows"]}
        self.assertIn("req-bridge-1", rows)
        bridge = rows["req-bridge-1"]
        self.assertEqual(bridge.get("mcp_tool_calls"), 2, events.text)
        self.assertEqual(bridge.get("mcp_rounds"), 3, events.text)
        self.assertIn("mcp_tool_calls", rows["req-plain-3"], events.text)
        self.assertIn("mcp_rounds", rows["req-plain-3"], events.text)
        self.assertIsNone(rows["req-plain-3"].get("mcp_tool_calls"), events.text)
        self.assertIsNone(rows["req-plain-3"].get("mcp_rounds"), events.text)

        estimate_calls = []

        def fake_estimate(admin_db, model, tokens_in, tokens_out, cached_tokens, **kwargs):
            estimate_calls.append((model, tokens_in, tokens_out, cached_tokens))
            return {"estimated_cost_micros": 195, "currency": "USD"}

        with mock.patch.object(
            main.catalog_governance_module, "estimate_usage_cost", side_effect=fake_estimate
        ):
            found = await self.client.get("/api/usage/events/by-request/req-bridge-1")
        self.assertEqual(found.status_code, 200, found.text)
        found_body = found.json()
        self.assertEqual(found_body["event"]["mcp_tool_calls"], 2, found.text)
        self.assertEqual(found_body["event"]["mcp_rounds"], 3, found.text)
        calls = found_body.get("mcp_calls")
        self.assertIsInstance(calls, list, found.text)
        self.assertEqual(len(calls), 2, found.text)
        by_index = sorted(calls, key=lambda item: item.get("call_index", item.get("round", 0)))
        self.assertEqual(by_index[0].get("round"), 1)
        self.assertEqual(by_index[0].get("server_name"), "srv")
        self.assertEqual(by_index[0].get("tool_name"), "weather")
        self.assertEqual(by_index[0].get("outcome"), "ok")
        self.assertEqual(by_index[0].get("duration_ms"), 42)
        self.assertEqual(by_index[1].get("outcome"), "timeout")
        self.assertEqual(by_index[1].get("tool_name"), "search")
        self.assertEqual(found_body.get("estimated_cost"), {"estimated_cost_micros": 195, "currency": "USD"})
        self.assertEqual(
            estimate_calls,
            [("m-alpha", 20, 8, 0)],
            "费用估算仍按模型与令牌输入，不因 MCP 计数改变",
        )
        self.assertEqual(estimate_calls[0][1], found_body["event"]["tokens_in"])
        self.assertEqual(estimate_calls[0][2], found_body["event"]["tokens_out"])

        plain = await self.client.get("/api/usage/events/by-request/req-plain-3")
        self.assertEqual(plain.status_code, 200, plain.text)
        plain_body = plain.json()
        self.assertIn("mcp_tool_calls", plain_body["event"], plain.text)
        self.assertIn("mcp_rounds", plain_body["event"], plain.text)
        self.assertIsNone(plain_body["event"].get("mcp_tool_calls"), plain.text)
        self.assertIsNone(plain_body["event"].get("mcp_rounds"), plain.text)
        self.assertIn("mcp_calls", plain_body, "按请求接口应返回 mcp_calls 字段: " + plain.text)
        self.assertFalse(plain_body.get("mcp_calls"), "非桥接请求不应有调用明细: " + plain.text)

        # 数据范围隔离：org-a 范围账号看不到 org-b 的事件与明细。
        scoped = {
            "unrestricted": False,
            "org_ids": ["org-a"],
            "projects": None,
            "role": "org_member",
            "admin_org_ids": ["org-a"],
        }
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scoped):
            scoped_events = await self.client.get("/api/usage/events?limit=20")
            self.assertEqual(scoped_events.status_code, 200, scoped_events.text)
            visible = {row["request_id"] for row in scoped_events.json()["rows"]}
            self.assertEqual(visible, {"req-bridge-1", "req-plain-3"}, scoped_events.text)
            other = await self.client.get("/api/usage/events/by-request/req-failed-2")
            self.assertEqual(other.status_code, 200, other.text)
            self.assertIsNone(other.json()["event"], other.text)
            self.assertFalse(other.json().get("mcp_calls"), other.text)
            other_events = await self.client.get("/api/usage/events?org=org-b")
            self.assertEqual(other_events.status_code, 200, other_events.text)
            self.assertEqual(other_events.json()["total"], 0, other_events.text)

        # 权限：cost_admin 没有 usage.events.read，应拒绝。
        self._set_role("cost_admin", "root")
        denied = await self.client.get("/api/usage/events")
        self.assertEqual(denied.status_code, 403, denied.text)
        self._set_role("platform_admin", "root")

        # 老用量库缺列缺表：按空值返回，不拦读取。
        with mock.patch.object(main, "USAGE_DB", str(self.old_usage)):
            old_events = await self.client.get("/api/usage/events?limit=20")
            self.assertEqual(old_events.status_code, 200, old_events.text)
            old_rows = {row["request_id"]: row for row in old_events.json()["rows"]}
            self.assertIn("mcp_tool_calls", old_rows["req-old-1"], old_events.text)
            self.assertIn("mcp_rounds", old_rows["req-old-1"], old_events.text)
            self.assertIsNone(old_rows["req-old-1"].get("mcp_tool_calls"), old_events.text)
            self.assertIsNone(old_rows["req-old-1"].get("mcp_rounds"), old_events.text)
            old_found = await self.client.get("/api/usage/events/by-request/req-old-1")
            self.assertEqual(old_found.status_code, 200, old_found.text)
            self.assertIn("mcp_tool_calls", old_found.json()["event"], old_found.text)
            self.assertIn("mcp_rounds", old_found.json()["event"], old_found.text)
            self.assertIsNone(old_found.json()["event"].get("mcp_tool_calls"), old_found.text)
            self.assertIn("mcp_calls", old_found.json(), old_found.text)
            self.assertFalse(old_found.json().get("mcp_calls"), old_found.text)

        # 对话 usage_events 工具同步计数与按请求明细字段。
        tool_result = chat_tools.tool_usage_events({})
        self.assertTrue(tool_result.get("ok"), tool_result)
        tool_rows = {row["request_id"]: row for row in tool_result.get("events", [])}
        self.assertEqual(tool_rows["req-bridge-1"].get("mcp_tool_calls"), 2, tool_result)
        self.assertEqual(tool_rows["req-bridge-1"].get("mcp_rounds"), 3, tool_result)
        self.assertIn("mcp_tool_calls", tool_rows["req-plain-3"], tool_result)
        self.assertIn("mcp_rounds", tool_rows["req-plain-3"], tool_result)
        self.assertIsNone(tool_rows["req-plain-3"].get("mcp_tool_calls"), tool_result)
        self.assertEqual(READ_TOOL_ACTIONS.get("usage_events"), "usage.events.read")

        # 配置审计：凭据变更只留掩码与指纹。
        changes = await self.client.get("/api/changes?limit=20")
        self.assertEqual(changes.status_code, 200, changes.text)
        self.assertNotIn(SECRET_SENTINEL, changes.text, "审计响应不得含凭证明文")
        self.assertNotIn(CIPHERTEXT_SENTINEL, changes.text, "审计响应不得含密文")
        audit_row = next(
            (row for row in changes.json()["changes"] if row.get("change_id") == "c-cred-1"),
            None,
        )
        self.assertIsNotNone(audit_row, changes.text)
        audit_text = json.dumps(audit_row, ensure_ascii=False)
        self.assertIn("fp-352", audit_text)
        self.assertNotIn(SECRET_SENTINEL, audit_text)
        self.assertNotIn(CIPHERTEXT_SENTINEL, audit_text)

    async def test_history_guard_existing_sensitive_ops_unchanged(self):
        missing = [op for op in EXISTING_SENSITIVE_OPS if op not in main.SENSITIVE_CHANGE_OPS]
        self.assertEqual(missing, [], "既有敏感操作列入不得被移除")
