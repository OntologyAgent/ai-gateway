"""议题 #201：从模板目录两步新建接入方并勾选模型开通线路后端单测。

覆盖：
- AC-1 两段确认三路径：首段确认前取消零变化；首段落库后次段取消保留接入方；
  两段确认后密钥仅返回掩码/指纹、所选模型启用线路随文档提交、应用后触发重载并写审计；
- AC-2 ChatUI 四类写表单：provider_upsert / provider_set_secret / endpoint_upsert /
  model_sync 的服务端字段校验与 422 字段错误、密码框零回显、单表单取消零变化且已落库
  对象保留、二次验证沿用、无权限角色两线均被拒；
- AC-3 模型列表不可用边界：拉取失败返回显式错误而非空模型、模板无 models_url 显式报错、
  检测只读不落库；非法变更文档被拒零变化；补齐合法值后走同一链路成功。

只改测试与 Mock：临时 SQLite、ASGI 真路由、补丁 `_run_admin` / `_gateway_reload` /
`_record_reload` 与网关模型列表调用，不连网络、不写真实库。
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
from server.system import model_sync

PASSWORD = "StrongPassw0rd!"
SECRET = "sk-201-stage-two-secret-0123456789"

PROVIDER_OP = {
    "op": "provider.upsert",
    "id": "pv-201",
    "name": "回归接入方",
    "credential_ref": "PV_201_API_KEY",
    "enabled": True,
    "type": "deepseek",
}
SECRET_OP = {"op": "provider.set_secret", "id": "pv-201", "secret": SECRET}
LINE_OP = {
    "op": "endpoint.upsert",
    "id": "pv-201-deepseek-flash-chat",
    "provider_id": "pv-201",
    "model_name": "deepseek-flash",
    "native_format": "openai_chat",
    "upstream_model": "deepseek-flash",
    "base_url": "https://api.deepseek.com",
    "model_kind": "chat",
    "priority": 100,
    "enabled": True,
}

MODEL_SYNC_PRESET = {
    "preset_id": "deepseek",
    "name": "DeepSeek",
    "protocols": ["anthropic_messages", "openai_chat"],
    "base_urls": {
        "anthropic_messages": "https://api.deepseek.com/anthropic",
        "openai_chat": "https://api.deepseek.com",
    },
    "default_models": [
        {
            "client": "deepseek-flash",
            "upstream": "deepseek-flash",
            "context_window": 1048576,
            "max_output_tokens": 393216,
            "input_modalities": ["text", "image"],
            "effort_levels": ["low", "high"],
            "effort_default": "high",
        }
    ],
}


def _report_for(doc: dict) -> dict:
    """模拟网关二进制的 plan/apply 报告：变更条目与真实形状一致，密钥只回掩码与指纹。"""
    changes = []
    for op in doc.get("ops", []):
        name = op.get("op")
        if name == "provider.set_secret":
            changes.append(
                {
                    "op": name,
                    "id": op.get("id"),
                    "secret": None,
                    "before": None,
                    "after": {"credential_hint": "sk-2…789", "credential_fingerprint": "fp-201-stage"},
                }
            )
        elif name == "provider.upsert":
            changes.append(
                {
                    "op": name,
                    "id": op.get("id"),
                    "before": None,
                    "after": {"name": op.get("name"), "enabled": bool(op.get("enabled"))},
                }
            )
        elif name == "endpoint.upsert":
            changes.append(
                {
                    "op": name,
                    "id": op.get("id"),
                    "before": None,
                    "after": {
                        "model_name": op.get("model_name"),
                        "native_format": op.get("native_format"),
                        "enabled": bool(op.get("enabled")),
                    },
                }
            )
        else:
            changes.append({"op": name, "id": op.get("id")})
    return {"ok": True, "changes": changes, "reload_required": True}


class ProviderWizardFlowTests(unittest.IsolatedAsyncioTestCase):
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
                credential_mode TEXT, credential_ciphertext TEXT, credential_hint TEXT,
                credential_fingerprint TEXT, logo TEXT, logo_color TEXT, type TEXT,
                website TEXT, api_key_url TEXT, sort_order INTEGER
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER,
                enabled INTEGER, model_version TEXT, context_window INTEGER,
                max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT,
                effort_default TEXT
            );
            INSERT INTO providers (id, name, credential_ref, enabled, type)
                VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1, 'deepseek');
            INSERT INTO providers (id, name, credential_ref, enabled, type)
                VALUES ('custom', '自定义', 'CUSTOM_API_KEY', 1, NULL);
            INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model,
                base_url, model_kind, priority, enabled)
                VALUES ('deepseek-legacy-chat', 'deepseek', 'legacy', 'openai_chat',
                'legacy-up', 'https://api.deepseek.com', 'chat', 10, 1);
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
            "session_id": "sess-201",
        }
        self.role = "platform_admin"
        self.run_admin_calls: list[tuple[dict, bool]] = []
        self.reload_calls = 0
        self.record_reload = mock.AsyncMock()
        self.registry_before = self._registry_snapshot()

        async def fake_run_admin(doc, plan_only):
            copied = json.loads(json.dumps(doc))
            self.run_admin_calls.append((copied, plan_only))
            return 0, _report_for(copied), None, None

        async def fake_gateway_reload():
            self.reload_calls += 1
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
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _registry_snapshot(self) -> tuple:
        conn = sqlite3.connect(self.registry)
        try:
            providers = conn.execute(
                "SELECT id, name, credential_ref, enabled, type FROM providers ORDER BY id"
            ).fetchall()
            endpoints = conn.execute(
                "SELECT id, provider_id, model_name, native_format, enabled FROM endpoints ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        return tuple(providers), tuple(endpoints)

    def _apply_calls(self) -> list[dict]:
        return [doc for doc, plan_only in self.run_admin_calls if not plan_only]

    def _plan_calls(self) -> list[dict]:
        return [doc for doc, plan_only in self.run_admin_calls if plan_only]

    async def _plan(self, ops: list[dict], reason: str = "回归 #201", form: dict | None = None):
        body: dict = {"ops": ops, "reason": reason}
        if form is not None:
            body["form"] = form
        return await self.client.post("/api/change/plan", json=body)

    async def _apply(self, token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else {}
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    def _reauth_proof(self, token: str) -> str:
        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            main.REAUTH_TTL_SECONDS,
        )
        return issued["token"]

    # ── AC-1 页面线两段确认三路径 ────────────────────────────────────────────

    async def test_ac1_stage_one_cancel_zero_change_and_stage_two_cancel_keeps_provider(self):
        planned = await self._plan([PROVIDER_OP])
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertEqual(body["report"]["changes"][0]["op"], "provider.upsert")
        self.assertFalse(body["reauth"]["required"], "首段建接入方不要求二次验证")
        token_one = body["change_token"]
        self.assertTrue(token_one)
        self.assertEqual(len(self._plan_calls()), 1)
        self.assertEqual(self._apply_calls(), [], "首段确认前取消不得应用任何变更")
        self.assertEqual(self.reload_calls, 0)
        self.record_reload.assert_not_awaited()

        applied = await self._apply(token_one)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(applied.json()["reload"]["called"], True)
        self.assertEqual(len(self._apply_calls()), 1)
        applied_doc = self._apply_calls()[0]
        self.assertEqual([op["op"] for op in applied_doc["ops"]], ["provider.upsert"], "首段只落接入方")
        self.assertNotIn(SECRET, applied.text)
        self.assertEqual(self.reload_calls, 1)
        self.assertEqual(self.record_reload.await_count, 1)

        # 次段（仅密钥，无线路）先预览；次段确认前取消保留已建接入方，不产生第二笔应用。
        planned_two = await self._plan([SECRET_OP])
        self.assertEqual(planned_two.status_code, 200, planned_two.text)
        body_two = planned_two.json()
        self.assertTrue(body_two["reauth"]["required"], "次段写密钥沿用二次验证")
        self.assertEqual(body_two["reauth"]["ops"], ["provider.set_secret"])
        self.assertTrue(body_two["change_token"])
        self.assertNotIn(SECRET, planned_two.text)
        self.assertEqual([c["op"] for c in body_two["report"]["changes"]], ["provider.set_secret"])
        self.assertEqual(
            set(body_two["report"]["changes"][0]["after"]),
            {"credential_hint", "credential_fingerprint"},
            "计划报告只回掩码与指纹",
        )
        self.assertEqual(len(self._apply_calls()), 1, "次段取消不产生新的应用，已建接入方保留")
        self.assertEqual(self.reload_calls, 1)
        self.assertEqual(self.record_reload.await_count, 1)
        self.assertIn(body_two["change_token"], main._plans)
        self.assertFalse(main._plans[body_two["change_token"]]["used"])

    async def test_ac1_stage_two_secret_and_enabled_lines_apply_masked_fingerprint_and_reload(self):
        # 次段确认：所选模型启用线路 + 加密密钥在同一份文档落库。
        planned = await self._plan([SECRET_OP, LINE_OP])
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["provider.set_secret"])
        token = body["change_token"]
        self.assertTrue(token)
        self.assertNotIn(SECRET, planned.text, "计划响应不得回显密钥明文")
        set_change = next(c for c in body["report"]["changes"] if c["op"] == "provider.set_secret")
        self.assertEqual(set(set_change["after"]), {"credential_hint", "credential_fingerprint"})
        line_change = next(c for c in body["report"]["changes"] if c["op"] == "endpoint.upsert")
        self.assertEqual(line_change["after"]["enabled"], True)
        forward = self._plan_calls()[-1]
        self.assertEqual(forward["ops"][0]["secret"], SECRET, "明文只在提交给网关的文档里传给网关")
        self.assertEqual(forward["ops"][1]["enabled"], True, "所选模型线路按启用提交")
        self.assertEqual(self._apply_calls(), [])

        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["ops"], ["provider.set_secret"])
        self.assertEqual(self._apply_calls(), [], "二次验证缺失不得落库")

        bad = await self._apply(token, proof="not-valid")
        self.assertEqual(bad.status_code, 403, bad.text)
        self.assertEqual(bad.json()["error"], "reauth_invalid")
        self.assertEqual(self._apply_calls(), [], "二次验证无效不得落库")

        applied = await self._apply(token, proof=self._reauth_proof(token))
        self.assertEqual(applied.status_code, 200, applied.text)
        body_applied = applied.json()
        self.assertEqual(body_applied["exit_code"], 0)
        self.assertEqual(body_applied["reload"]["called"], True)
        self.assertEqual(body_applied["reload"]["ok"], True)
        self.assertNotIn(SECRET, applied.text, "应用响应不得回显密钥明文")
        applied_change = next(c for c in body_applied["report"]["changes"] if c["op"] == "provider.set_secret")
        self.assertEqual(set(applied_change["after"]), {"credential_hint", "credential_fingerprint"})
        self.assertEqual(len(self._apply_calls()), 1)
        applied_doc = self._apply_calls()[0]
        self.assertEqual([op["op"] for op in applied_doc["ops"]], ["provider.set_secret", "endpoint.upsert"])
        self.assertEqual(applied_doc["ops"][1]["enabled"], True)
        self.assertEqual(self.reload_calls, 1)
        self.assertEqual(self.record_reload.await_count, 1)
        reload_args = self.record_reload.await_args.args
        self.assertEqual(reload_args[0], "127.0.0.1")
        self.assertEqual(reload_args[1], {"called": True, "ok": True, "detail": None, "endpoint_count": 1})
        self.assertEqual(reload_args[2], applied_doc["change_id"])

    # ── AC-2 ChatUI 四表单 ──────────────────────────────────────────────────

    async def test_ac2_chat_four_forms_validate_fields_and_password_zero_echo(self):
        for kind in ("provider_upsert", "provider_set_secret", "endpoint_upsert", "model_sync"):
            spec = await self.client.get(f"/api/forms/{kind}")
            self.assertEqual(spec.status_code, 200, (kind, spec.text))
            payload = spec.json()
            self.assertEqual(payload["kind"], kind)
            self.assertEqual(payload["action"], "plan_" + kind)
            self.assertTrue(payload["fields"], kind)
        secret_spec = (await self.client.get("/api/forms/provider_set_secret")).json()
        secret_field = {field["name"]: field for field in secret_spec["fields"]}["secret"]
        self.assertEqual(secret_field["type"], "password")
        self.assertEqual(secret_field.get("value", ""), "")
        self.assertNotIn(SECRET, json.dumps(secret_spec, ensure_ascii=False))

        invalid_cases = [
            ("provider_upsert", {"id": "Bad ID", "name": "", "enabled": "true"}, {"id", "name"}),
            ("provider_upsert", {"id": "pv-201", "name": "回归", "logo_color": "red"}, {"logo_color"}),
            ("provider_set_secret", {"id": "pv-201", "secret": "short"}, {"secret"}),
            ("provider_set_secret", {"id": "pv-201", "secret": "sk 201 bad secret"}, {"secret"}),
            (
                "endpoint_upsert",
                {
                    "id": "pv-201-line",
                    "provider_id": "pv-201",
                    "model_name": "m",
                    "native_format": "bogus",
                    "upstream_model": "m",
                    "base_url": "http://example.com",
                    "model_kind": "image",
                    "priority": "abc",
                    "enabled": "true",
                },
                {"native_format", "base_url", "model_kind", "priority"},
            ),
            ("model_sync", {"provider_id": "Bad ID"}, {"provider_id"}),
        ]
        for kind, values, expected_fields in invalid_cases:
            response = await self.client.post("/api/forms/validate", json={"kind": kind, "values": values})
            self.assertEqual(response.status_code, 422, (kind, values, response.text))
            body = response.json()
            self.assertEqual(body["error"], "form_validation_failed", kind)
            fields = {item["field"] for item in body["errors"]}
            self.assertTrue(expected_fields.issubset(fields), (kind, expected_fields, fields))
            for error in body["errors"]:
                self.assertTrue(error["label"], (kind, error))
                self.assertTrue(error["message"], (kind, error))
            self.assertNotIn("sk 201 bad secret", response.text, "校验响应不得回显密钥值")

        valid_cases = [
            ("provider_upsert", {"id": "pv-201", "name": "回归接入方", "enabled": "true"}),
            ("provider_set_secret", {"id": "pv-201", "secret": SECRET}),
            (
                "endpoint_upsert",
                {
                    "id": "pv-201-line",
                    "provider_id": "pv-201",
                    "model_name": "m",
                    "native_format": "openai_chat",
                    "upstream_model": "m",
                    "base_url": "https://api.deepseek.com",
                    "model_kind": "chat",
                    "priority": "100",
                    "enabled": "true",
                },
            ),
            ("model_sync", {"provider_id": "pv-201"}),
        ]
        for kind, values in valid_cases:
            response = await self.client.post("/api/forms/validate", json={"kind": kind, "values": values})
            self.assertEqual(response.status_code, 200, (kind, response.text))
            self.assertEqual(response.json(), {"ok": True})
            self.assertNotIn(SECRET, response.text, "校验成功也不得回显密钥值")

        self.assertEqual(self.run_admin_calls, [], "字段校验只读，不调用网关或生成变更")
        self.assertEqual(main._plans, {})
        self.assertEqual(self.reload_calls, 0)

    async def test_ac2_chat_single_form_cancel_zero_change_and_previous_applied_kept(self):
        first = await self._plan([PROVIDER_OP])
        self.assertEqual(first.status_code, 200, first.text)
        token_one = first.json()["change_token"]
        self.assertEqual(self._apply_calls(), [], "单表单确认前取消不产生该表单变更")

        applied_first = await self._apply(token_one)
        self.assertEqual(applied_first.status_code, 200, applied_first.text)
        self.assertEqual(len(self._apply_calls()), 1)
        self.assertEqual([op["op"] for op in self._apply_calls()[0]["ops"]], ["provider.upsert"])
        self.assertEqual(self.reload_calls, 1)

        second = await self._plan([LINE_OP])
        self.assertEqual(second.status_code, 200, second.text)
        token_two = second.json()["change_token"]
        self.assertTrue(token_two)
        # 第二个表单取消：不应用第二份计划，也不回滚第一份已落库对象。
        self.assertEqual(len(self._apply_calls()), 1, "取消第二个表单不产生变更，已落库对象保留")
        self.assertEqual(self.reload_calls, 1)
        self.assertEqual(self.record_reload.await_count, 1)
        self.assertEqual([op["op"] for op in self._apply_calls()[0]["ops"]], ["provider.upsert"])
        self.assertIn(token_two, main._plans)

        applied_second = await self._apply(token_two)
        self.assertEqual(applied_second.status_code, 200, applied_second.text)
        self.assertEqual(len(self._apply_calls()), 2)
        self.assertEqual([op["op"] for op in self._apply_calls()[1]["ops"]], ["endpoint.upsert"])
        self.assertEqual(self.reload_calls, 2)
        self.assertEqual(self.record_reload.await_count, 2)

    async def test_ac2_chat_four_forms_reauth_and_unprivileged_roles_rejected(self):
        # 四类表单均按既有动作判权：写表单 config.write，模型检测 probe.run。
        valid_plan_ops = {
            "provider_upsert": [PROVIDER_OP],
            "provider_set_secret": [SECRET_OP],
            "endpoint_upsert": [LINE_OP],
        }
        valid_values = {
            "provider_upsert": {"id": "pv-201", "name": "回归接入方", "enabled": "true"},
            "provider_set_secret": {"id": "pv-201", "secret": SECRET},
            "endpoint_upsert": {
                "id": "pv-201-line",
                "provider_id": "pv-201",
                "model_name": "m",
                "native_format": "openai_chat",
                "upstream_model": "m",
                "base_url": "https://api.deepseek.com",
                "model_kind": "chat",
                "priority": "100",
                "enabled": "true",
            },
        }
        ok_sync = {
            "provider_id": "deepseek",
            "preset": MODEL_SYNC_PRESET,
            "models": [{"id": "deepseek-flash", "name": ""}],
            "sampled_at": "2026-12-31T00:00:00Z",
        }
        with mock.patch.object(model_sync, "_gateway_call", return_value=(ok_sync, None)) as gateway:
            for role in ("internal_readonly", "cost_admin"):
                self.role = role
                for kind, action in (
                    ("provider_upsert", "config.write"),
                    ("provider_set_secret", "config.write"),
                    ("endpoint_upsert", "config.write"),
                ):
                    spec = await self.client.get(f"/api/forms/{kind}")
                    self.assertEqual(spec.status_code, 403, (role, kind))
                    self.assertEqual(spec.json()["error"], "forbidden")
                    self.assertEqual(spec.json()["action"], action)
                    validated = await self.client.post(
                        "/api/forms/validate", json={"kind": kind, "values": valid_values[kind]}
                    )
                    self.assertEqual(validated.status_code, 403, (role, kind))
                    self.assertEqual(validated.json()["action"], action)
                    planned = await self._plan(valid_plan_ops[kind])
                    self.assertEqual(planned.status_code, 403, (role, kind))
                    self.assertEqual(planned.json()["action"], action)
                spec = await self.client.get("/api/forms/model_sync")
                self.assertEqual(spec.status_code, 403, role)
                self.assertEqual(spec.json()["action"], "probe.run")
                validated = await self.client.post(
                    "/api/forms/validate", json={"kind": "model_sync", "values": {"provider_id": "deepseek"}}
                )
                self.assertEqual(validated.status_code, 403, role)
                self.assertEqual(validated.json()["action"], "probe.run")
                synced = await self.client.post("/api/providers/deepseek/model-sync")
                self.assertEqual(synced.status_code, 403, role)
                self.assertEqual(synced.json()["action"], "probe.run")
            gateway.assert_not_called()
        self.assertEqual(self.run_admin_calls, [], "无权限被拒零变化")
        self.assertEqual(main._plans, {})

        self.role = "ops"
        allowed_spec = await self.client.get("/api/forms/provider_upsert")
        self.assertEqual(allowed_spec.status_code, 200, allowed_spec.text)
        allowed_plan = await self._plan([PROVIDER_OP])
        self.assertEqual(allowed_plan.status_code, 200, allowed_plan.text)
        with mock.patch.object(model_sync, "_gateway_call", return_value=(ok_sync, None)):
            allowed_sync = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(allowed_sync.status_code, 200, allowed_sync.text)
        self.assertTrue(allowed_sync.json()["ok"])

    # ── AC-3 模型列表不可用与校验/权限边界 ───────────────────────────────────

    async def test_ac3_model_sync_fetch_failure_is_explicit_error_and_zero_change(self):
        with mock.patch.object(
            model_sync, "_gateway_call", return_value=({"error": "models_http_error", "status": 502}, 502)
        ):
            response = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(response.status_code, 502, response.text)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "models_http_error")
        self.assertEqual(body["status"], 502)
        self.assertNotIn("new_models", body, "拉取失败不得静默当作空模型清单")
        self.assertEqual(self.run_admin_calls, [], "检测只读，不产生变更")
        self.assertEqual(self._registry_snapshot(), self.registry_before)
        self.assertEqual(main._plans, {})

        with mock.patch.object(model_sync, "_gateway_call", return_value=({"error": "credential_unavailable"}, 409)):
            unavailable = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(unavailable.status_code, 409, unavailable.text)
        self.assertEqual(unavailable.json()["error"], "credential_unavailable")
        self.assertFalse(unavailable.json()["ok"])
        self.assertNotIn("new_models", unavailable.json())

        # 模板无模型列表能力（type 为空）直接显式报错，不调用网关。
        with mock.patch.object(model_sync, "_gateway_call") as gateway:
            missing = await self.client.post("/api/providers/custom/model-sync")
        self.assertEqual(missing.status_code, 422, missing.text)
        self.assertEqual(missing.json()["error"], "models_url_missing")
        gateway.assert_not_called()

        # 检测成功只返回候选线路（不落库）；拉取失败后的非法编号仍按字段校验拒绝。
        ok_sync = {
            "provider_id": "deepseek",
            "preset": MODEL_SYNC_PRESET,
            "models": [{"id": "deepseek-flash", "name": ""}],
            "sampled_at": "2026-12-31T00:00:00Z",
        }
        with mock.patch.object(model_sync, "_gateway_call", return_value=(ok_sync, None)):
            detected = await self.client.post("/api/providers/deepseek/model-sync")
        self.assertEqual(detected.status_code, 200, detected.text)
        candidate = detected.json()["new_models"][0]
        self.assertEqual(candidate["lines"][0]["op"]["op"], "endpoint.upsert")
        self.assertEqual(candidate["lines"][0]["op"]["enabled"], True)
        self.assertEqual(self.run_admin_calls, [], "检测成功也不自动创建线路")
        self.assertEqual(self._registry_snapshot(), self.registry_before)

        bad_id = await self.client.post("/api/providers/BAD%20ID/model-sync")
        self.assertEqual(bad_id.status_code, 422, bad_id.text)
        self.assertEqual(bad_id.json()["error"], "form_validation_failed")
        self.assertIn("provider_id", {item["field"] for item in bad_id.json()["errors"]})

    async def test_ac3_invalid_change_plan_rejected_with_zero_change_and_fixed_path_succeeds(self):
        invalid_docs = [
            ([{**PROVIDER_OP, "id": "Bad ID"}], {"id"}),
            ([{"op": "provider.set_secret", "id": "pv-201", "secret": "short"}], {"secret"}),
            (
                [
                    {
                        **LINE_OP,
                        "native_format": "bogus",
                        "base_url": "http://example.com",
                        "model_kind": "image",
                        "priority": "abc",
                    }
                ],
                {"native_format", "base_url", "model_kind", "priority"},
            ),
            ([PROVIDER_OP, {"op": "provider.set_secret", "id": "pv-201", "secret": "short"}], {"secret"}),
        ]
        for ops, expected_fields in invalid_docs:
            response = await self._plan(ops)
            self.assertEqual(response.status_code, 422, (ops, response.text))
            body = response.json()
            self.assertEqual(body["error"], "form_validation_failed")
            fields = {item["field"] for item in body["errors"]}
            self.assertTrue(expected_fields.issubset(fields), (expected_fields, fields))
        self.assertEqual(self.run_admin_calls, [], "非法输入被拒且零变化")
        self.assertEqual(main._plans, {})
        self.assertEqual(self.reload_calls, 0)

        # 补齐合法值后走同一链路成功（补一条启用线路）。
        fixed = await self._plan([LINE_OP])
        self.assertEqual(fixed.status_code, 200, fixed.text)
        token = fixed.json()["change_token"]
        self.assertTrue(token)
        applied = await self._apply(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(self._apply_calls()[0]["ops"][0]["op"], "endpoint.upsert")
        self.assertEqual(self._apply_calls()[0]["ops"][0]["enabled"], True)
        self.assertEqual(self.reload_calls, 1)
        self.assertEqual(self.record_reload.await_count, 1)


if __name__ == "__main__":
    unittest.main()
