"""议题 #237 表单与对话一一对应：服务端完整字段校验测试（先失败、实现后转绿）。

覆盖：
- 新增只读字段规格接口 GET /api/forms/{kind} 与校验接口 POST /api/forms/validate；
- POST /api/change/plan 对声明 form 与未声明 form 的请求都做完整字段校验；
- 20 个独立 API 类写表单路由在权限检查后、执行前做同一校验；
- 写表单全集（含 #78 路由策略写表单）全量枚举、停用对象整行预填、非表单入口不回归；
- 历史守卫：propose 草稿 partial 校验、旧字符串校验接口兼容、停用对象预填不默认启用。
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
from server.chat import write as chat_write
from server.chat.forms import WRITE_KIND_ORDER
from server.core.v12_schema import V12_SCHEMA_SQL
from server.system import model_sync as model_sync_module
from server.tracking import store as tracking_store

PASSWORD = "StrongPassw0rd!"

# 20 个独立 API 类写表单（设计「提交与预览入口强制执行」）：16 个有可提交非法字段，4 个只有只读展示字段。
INDEPENDENT_KINDS = {
    "alert_channel_upsert",
    "alert_rule_upsert",
    "alert_silence_add",
    "alert_silence_end",
    "alert_event_ack",
    "alert_evaluate",
    "account_create",
    "account_disable",
    "account_enable",
    "account_role",
    "account_invite",
    "account_reset_password",
    "backup",
    "reload",
    "tracking_run",
    "tracking_proposal_ignore",
    "tracking_proposal_reject",
    "subscription_lifecycle_run",
    "cost_allocation_run",
    "model_sync",
}
INDEPENDENT_NO_INPUT_KINDS = {
    "alert_evaluate",
    "backup",
    "reload",
    "subscription_lifecycle_run",
}

ORG_VALID = {"id": "org-a", "kind": "internal", "enabled": "true", "name": "研发部"}
PROVIDER_VALID = {"id": "deepseek", "name": "DeepSeek", "enabled": "true"}
ENDPOINT_VALID = {
    "id": "ep-a",
    "provider_id": "deepseek",
    "model_name": "deepseek-v4",
    "native_format": "openai_chat",
    "upstream_model": "deepseek-v4",
    "base_url": "https://api.deepseek.com",
    "model_kind": "chat",
    "priority": "100",
    "enabled": "true",
}
PRICE_VALID = {
    "id": "p1",
    "model": "m",
    "currency": "USD",
    "input_price_micros": "1",
    "output_price_micros": "1",
    "cache_read_price_micros": "1",
    "effective_from": "2026-01-01T00:00:00Z",
}
RULE_VALID = {
    "id": "r1",
    "model": "m",
    "currency": "USD",
    "pricing_model_type": "rule_set",
    "rule_json": '{"include_base_price": true}',
    "effective_from": "2026-01-01T00:00:00Z",
}
ALERT_RULE_VALID = {
    "id": "rule-1",
    "kind": "quota_threshold",
    "name": "配额阈值",
    "config_json": '{"thresholds": [50]}',
    "recipients": "ops@example.com",
    "subscriber_roles": "ops",
}
CHANNEL_WEBHOOK_VALID = {"id": "hook-1", "kind": "webhook", "name": "运维群", "url_ref": "HOOK_URL"}
CHANNEL_EMAIL_VALID = {
    "id": "mail-1",
    "kind": "email",
    "name": "邮件",
    "host": "smtp.example.com",
    "port": "465",
    "password_ref": "SMTP_PASS",
    "from": "a@example.com",
    "to": "b@example.com",
    "tls": "ssl",
}
QUOTA_VALID = {"scope_kind": "org", "scope_id": "org-a", "period": "month"}
MODEL_GROUP_VALID = {"id": "group-1", "display_name": "组", "sort_strategy": "priority", "visibility_mode": "all"}
SUB_COST_VALID = {"period": "2026-12", "holding_id": "sub-1", "amount": "12.5"}
KEY_EXPIRY_VALID = {"id": "k1", "expires_at": "2031-01-01T00:00:00Z"}

INVALID_FIELD_CASES = [
    ("org_upsert", {**ORG_VALID, "id": "Bad ID"}, {"id"}),
    ("org_upsert", {}, {"id"}),
    ("provider_upsert", {**PROVIDER_VALID, "id": "Bad ID"}, {"id"}),
    ("provider_upsert", {**PROVIDER_VALID, "logo_color": "red"}, {"logo_color"}),
    ("provider_upsert", {**PROVIDER_VALID, "website": "http://example.com"}, {"website"}),
    ("provider_upsert", {**PROVIDER_VALID, "sort_order": "abc"}, {"sort_order"}),
    ("provider_set_secret", {"id": "deepseek", "secret": "short"}, {"secret"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "native_format": "bogus"}, {"native_format"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "model_kind": "image"}, {"model_kind"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "priority": "abc"}, {"priority"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "priority": "10001"}, {"priority"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "priority": "-1"}, {"priority"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "context_window": "0"}, {"context_window"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "base_url": "http://example.com"}, {"base_url"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "input_modalities": "bogus"}, {"input_modalities"}),
    ("endpoint_upsert", {**ENDPOINT_VALID, "effort_default": "high"}, {"effort_default", "effort_levels"}),
    ("price_publish", {**PRICE_VALID, "input_price_micros": "abc"}, {"input_price_micros"}),
    ("price_publish", {**PRICE_VALID, "effective_from": "2026-01-01"}, {"effective_from"}),
    ("price_publish", {**PRICE_VALID, "effective_to": "2025-12-31T00:00:00Z"}, {"effective_to"}),
    ("price_rule_publish", {**RULE_VALID, "rule_json": "{bad"}, {"rule_json"}),
    ("alert_rule_upsert", {**ALERT_RULE_VALID, "config_json": "{bad"}, {"config_json"}),
    ("alert_channel_upsert", {**CHANNEL_WEBHOOK_VALID, "kind": "bogus"}, {"kind"}),
    ("alert_channel_upsert", {**CHANNEL_EMAIL_VALID, "port": "70000"}, {"port"}),
    ("quota_upsert", {**QUOTA_VALID, "max_requests": "-2"}, {"max_requests"}),
    ("model_group_upsert", {**MODEL_GROUP_VALID, "sort_order": "abc"}, {"sort_order"}),
    ("subscription_cost_record", {**SUB_COST_VALID, "period": "2026-13"}, {"period"}),
    ("key_set_expiry", {**KEY_EXPIRY_VALID, "expires_at": "2030-01-01"}, {"expires_at"}),
    ("alert_silence_add", {"reason": "维护", "hours": "0"}, {"hours"}),
    ("cost_allocation_run", {"period": "2026-13"}, {"period"}),
]


class FormParityBase(unittest.IsolatedAsyncioTestCase):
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

        conn = sqlite3.connect(self.admin)
        conn.executescript(V12_SCHEMA_SQL)
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT, cost_center TEXT, tenant_id TEXT);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT, expires_at TEXT, key_alias TEXT);"
            "INSERT INTO organizations VALUES ('org-off','internal',0,'停用组织','','t1');"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
        )
        conn.commit()
        conn.close()

        self.role = "platform_admin"
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.run_admin = mock.AsyncMock(
            return_value=(0, {"ok": True, "changes": [{"op": "setting.upsert"}], "reload_required": True}, None, None)
        )
        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
        self.record_reload = mock.AsyncMock()
        self.validate_v12_ops = mock.Mock(return_value=None)
        self.subscription_plan = mock.Mock(return_value=(0, {"ok": True, "changes": []}, None))
        self.detect_sync = mock.Mock(return_value=(200, {"ok": True}))
        self.runner = mock.Mock()
        self.runner.run_once = mock.Mock(return_value={"ok": True})
        self.tracking_runner = mock.Mock(return_value=self.runner)
        self.decide_proposal = mock.Mock()
        self.run_allocation = mock.Mock(return_value={"ok": True})
        self.plans: dict = {}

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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id: self.role),
            mock.patch.object(main, "_run_admin", self.run_admin),
            mock.patch.object(main, "_gateway_reload", self.gateway_reload),
            mock.patch.object(main, "_record_reload", self.record_reload),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(main, "_estimate_impact", mock.Mock(return_value={"available": True, "model_groups": [], "organizations": []})),
            mock.patch.object(main.catalog_governance_module, "validate_v12_ops", self.validate_v12_ops),
            mock.patch.object(main.subscription_service, "plan_change", self.subscription_plan),
            mock.patch.object(main.subscription_service, "run_allocation_draft", self.run_allocation),
            mock.patch.object(main, "_build_tracking_runner", self.tracking_runner),
            mock.patch.object(tracking_store, "decide_proposal", self.decide_proposal),
            mock.patch.object(model_sync_module, "detect_for_provider", self.detect_sync),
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

    def db_snapshots(self) -> dict:
        result = {}
        for name, path in (
            ("admin", self.admin),
            ("registry", self.registry),
            ("keys", self.keys),
            ("usage", self.usage),
        ):
            conn = sqlite3.connect(str(path))
            try:
                tables = [
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                ]
                data = {}
                for table in tables:
                    rows = conn.execute('SELECT * FROM "' + table + '" ORDER BY rowid').fetchall()
                    data[table] = rows
                result[name] = data
            finally:
                conn.close()
        return result

    def fields_map(self, kind: str) -> dict:
        return {field["name"]: field for field in chat_write.form_fields(kind)}

    def assert_error_shape(self, kind: str, errors: object) -> None:
        self.assertIsInstance(errors, list)
        self.assertTrue(errors, "错误列表不能为空")
        fields = self.fields_map(kind)
        for item in errors:
            self.assertIsInstance(item, dict)
            for key in ("field", "label", "message"):
                self.assertIn(key, item, item)
                self.assertTrue(str(item[key]).strip(), (kind, key, item))
            if item["field"] in fields:
                self.assertEqual(item["label"], fields[item["field"]]["label"], (kind, item))

    def assert_form_validation_error(self, response: httpx.Response, kind: str) -> dict:
        self.assertEqual(response.status_code, 422, response.text)
        body = response.json()
        self.assertEqual(body.get("error"), "form_validation_failed", body)
        self.assertTrue(str(body.get("detail") or "").strip(), body)
        self.assert_error_shape(kind, body.get("errors"))
        return body

    def error_fields(self, body: dict) -> set:
        return {str(item.get("field")) for item in body.get("errors") or []}


class FormValidationEndpointTests(FormParityBase):
    async def test_ac1_validate_endpoint_rejects_invalid_samples_with_field_errors(self):
        for kind, values, expected_fields in INVALID_FIELD_CASES:
            with self.subTest(kind=kind, values=values):
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": kind, "values": values}
                )
                body = self.assert_form_validation_error(response, kind)
                self.assertTrue(
                    expected_fields & self.error_fields(body),
                    f"{kind} 应指出 {sorted(expected_fields)}，实际 {sorted(self.error_fields(body))}",
                )

    async def test_ac1_validate_endpoint_accepts_valid_values_and_normalizes_without_side_effects(self):
        valid_cases = [
            ("org_upsert", ORG_VALID),
            ("org_upsert", {"id": "org-off", "kind": "internal", "enabled": "false", "name": "停用组织"}),
            ("provider_upsert", PROVIDER_VALID),
            ("endpoint_upsert", ENDPOINT_VALID),
            ("price_publish", PRICE_VALID),
            ("price_rule_publish", RULE_VALID),
            ("alert_channel_upsert", CHANNEL_WEBHOOK_VALID),
            ("alert_channel_upsert", CHANNEL_EMAIL_VALID),
            ("alert_rule_upsert", ALERT_RULE_VALID),
            ("quota_upsert", QUOTA_VALID),
            ("model_group_upsert", MODEL_GROUP_VALID),
            ("subscription_cost_record", SUB_COST_VALID),
            ("key_set_expiry", KEY_EXPIRY_VALID),
            ("cost_allocation_run", {"period": "2026-12"}),
            # 布尔、数字、数组与对象做等价归一：原生 JSON 值与表单文本值都接受
            (
                "endpoint_upsert",
                {
                    **ENDPOINT_VALID,
                    "enabled": True,
                    "priority": 100,
                    "context_window": 64000,
                    "input_modalities": ["text", "image"],
                    "effort_levels": ["low", "high"],
                    "effort_default": "high",
                },
            ),
            ("alert_rule_upsert", {**ALERT_RULE_VALID, "config_json": {"thresholds": [50, 80]}}),
        ]
        before = self.db_snapshots()
        for kind, values in valid_cases:
            with self.subTest(kind=kind, values=values):
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": kind, "values": values}
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertIs(body.get("ok"), True, body)
        self.assertEqual(self.db_snapshots(), before, "校验接口不能写库")
        self.assertEqual(self.plans, {}, "校验接口不能生成计划")
        self.run_admin.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.subscription_plan.assert_not_called()
        self.gateway_reload.assert_not_awaited()

    async def test_ac1_validate_endpoint_requires_session_permission_and_rejects_unknown_kind(self):
        # platform_admin 可读取规格、可校验
        spec = await self.client.get("/api/forms/org_upsert")
        self.assertEqual(spec.status_code, 200, spec.text)
        valid = await self.client.post(
            "/api/forms/validate", json={"kind": "org_upsert", "values": ORG_VALID}
        )
        self.assertEqual(valid.status_code, 200, valid.text)

        # ops 没有 key.write：校验与规格接口都按 kind 的写动作拒绝
        self.role = "ops"
        for method, path, payload in (
            ("POST", "/api/forms/validate", {"kind": "key_create", "values": {}}),
            ("GET", "/api/forms/key_create", None),
        ):
            with self.subTest(role="ops", path=path):
                response = await (
                    self.client.post(path, json=payload) if method == "POST" else self.client.get(path)
                )
                self.assertEqual(response.status_code, 403, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "forbidden", body)
                self.assertEqual(body.get("action"), "key.write", body)
                self.assertNotEqual(body.get("reason"), "unregistered_route", body)
        # ops 有 config.write：provider_upsert 可校验、可读规格
        response = await self.client.post(
            "/api/forms/validate", json={"kind": "provider_upsert", "values": PROVIDER_VALID}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get("/api/forms/provider_upsert")
        self.assertEqual(response.status_code, 200, response.text)

        # cost_admin 有 price.write 但没有 config.write：价格可校验，接入方被拒
        self.role = "cost_admin"
        response = await self.client.post(
            "/api/forms/validate", json={"kind": "price_publish", "values": PRICE_VALID}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get("/api/forms/price_publish")
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.post(
            "/api/forms/validate", json={"kind": "provider_upsert", "values": PROVIDER_VALID}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json().get("action"), "config.write", response.text)

        # 需要额外动作的 kind（subscription_lifecycle_run）：cost_admin 缺 config.write / reload.run
        for method, path, payload in (
            ("POST", "/api/forms/validate", {"kind": "subscription_lifecycle_run", "values": {}}),
            ("GET", "/api/forms/subscription_lifecycle_run", None),
        ):
            with self.subTest(role="cost_admin", path=path):
                response = await (
                    self.client.post(path, json=payload) if method == "POST" else self.client.get(path)
                )
                self.assertEqual(response.status_code, 403, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "forbidden", body)
                self.assertIn(body.get("action"), {"config.write", "reload.run"}, body)
        self.role = "platform_admin"
        response = await self.client.post(
            "/api/forms/validate", json={"kind": "subscription_lifecycle_run", "values": {}}
        )
        self.assertEqual(response.status_code, 200, response.text)

        # 未知 kind 明确 422，不静默放行
        response = await self.client.get("/api/forms/not_a_kind")
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn("fields", response.json())
        response = await self.client.post(
            "/api/forms/validate", json={"kind": "not_a_kind", "values": {}}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIsNot(response.json().get("ok"), True)

        # 未登录 401
        with mock.patch.object(main, "_session", return_value=None):
            for method, path, payload in (
                ("GET", "/api/forms/org_upsert", None),
                ("POST", "/api/forms/validate", {"kind": "org_upsert", "values": ORG_VALID}),
            ):
                with self.subTest(anonymous=path):
                    response = await (
                        self.client.post(path, json=payload) if method == "POST" else self.client.get(path)
                    )
                    self.assertEqual(response.status_code, 401, response.text)
                    self.assertEqual(response.json().get("error"), "unauthenticated", response.text)

    async def test_ac1_validate_errors_do_not_echo_secret_values(self):
        secret = "s3cr3t"
        response = await self.client.post(
            "/api/forms/validate",
            json={"kind": "provider_set_secret", "values": {"id": "deepseek", "secret": secret}},
        )
        body = self.assert_form_validation_error(response, "provider_set_secret")
        self.assertIn("secret", self.error_fields(body))
        self.assertNotIn(secret, response.text)
        self.assertNotIn(secret, json.dumps(body, ensure_ascii=False))


class ChangePlanValidationTests(FormParityBase):
    async def test_ac1_change_plan_validates_form_and_op_values_before_plan_flow(self):
        invalid_cases = [
            # 声明 form：按声明值校验
            (
                "with_form",
                {"ops": [{"op": "org.upsert", "id": "", "kind": "internal"}]},
                {"kind": "org_upsert", "values": {"id": "", "kind": "internal"}},
                "org_upsert",
                {"id"},
            ),
            # 不带 form：按 op 字段还原的字段值校验，同样不能跳过
            (
                "without_form",
                {"ops": [{"op": "org.upsert", "id": "", "kind": "internal"}]},
                None,
                "org_upsert",
                {"id"},
            ),
            # 多 op 编排：订阅创建按声明的 form 校验，先于订阅服务
            (
                "subscription_create",
                {"ops": [{"op": "billing_plan_holding.upsert", "template_id": "glm-coding-lite"}]},
                {
                    "kind": "subscription_create",
                    "values": {"template_id": "glm-coding-lite", "term": "month", "date": "2026-13-01"},
                },
                "subscription_create",
                {"date"},
            ),
            # 密钥轮换：宽限期非法时先拒绝，不进入计划
            (
                "key_rotate",
                {"ops": [{"op": "key.rotate", "id": "k1"}]},
                {"kind": "key_rotate", "values": {"grace_hours": "0"}},
                "key_rotate",
                {"grace_hours"},
            ),
            # 未知 form kind：失败关闭，不跳过校验
            (
                "unknown_form_kind",
                {"ops": [{"op": "org.upsert", "id": "org-a", "kind": "internal"}]},
                {"kind": "not_a_kind", "values": {}},
                None,
                None,
            ),
        ]
        for label, payload, form, kind, expected_fields in invalid_cases:
            with self.subTest(case=label):
                request_body = dict(payload)
                if form is not None:
                    request_body["form"] = form
                response = await self.client.post("/api/change/plan", json=request_body)
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "form_validation_failed", body)
                self.assertTrue(str(body.get("detail") or "").strip(), body)
                self.assertNotIn("change_id", body)
                self.assertNotIn("change_token", body)
                self.assert_error_shape(kind, body.get("errors")) if kind else self.assertTrue(body.get("errors"))
                if expected_fields is not None:
                    self.assertTrue(
                        expected_fields & self.error_fields(body),
                        f"应指出 {sorted(expected_fields)}，实际 {sorted(self.error_fields(body))}",
                    )
                self.assertEqual(self.plans, {}, "校验失败不能写入待确认计划")
                self.run_admin.assert_not_awaited()
                self.validate_v12_ops.assert_not_called()
                self.subscription_plan.assert_not_called()

        # 合法请求（带 form 与不带 form）仍走既有计划链路
        for label, payload in (
            (
                "valid_with_form",
                {
                    "ops": [{"op": "setting.upsert", "key": "usage.day_offset", "value": "+08:00"}],
                    "form": {"kind": "setting_upsert", "values": {"key": "usage.day_offset", "value": "+08:00"}},
                },
            ),
            (
                "valid_without_form",
                {"ops": [{"op": "setting.upsert", "key": "usage.day_offset", "value": "+08:00"}]},
            ),
        ):
            with self.subTest(case=label):
                self.run_admin.reset_mock()
                response = await self.client.post("/api/change/plan", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body.get("change_id"))
                self.assertTrue(body.get("change_token"))
                self.assertIn(body["change_token"], self.plans)
                self.run_admin.assert_awaited_once()
                self.plans.clear()
                self.run_admin.reset_mock()
                self.validate_v12_ops.reset_mock()

        # 不带 form 时 op 字段值非法同样被拒
        response = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "setting.upsert", "key": "usage.day_offset", "value": "+99:00"}]},
        )
        body = self.assert_form_validation_error(response, "setting_upsert")
        self.assertIn("value", self.error_fields(body))
        self.assertEqual(self.plans, {})
        self.run_admin.assert_not_awaited()
        self.validate_v12_ops.assert_not_called()


class FormSpecAndParityTests(FormParityBase):
    async def test_ac2_form_spec_matches_field_definitions_for_all_kinds(self):
        self.assertIn("routing_policy_update", WRITE_KIND_ORDER, "#78 路由策略写表单应纳入写表单全集")
        before = self.db_snapshots()
        for kind in WRITE_KIND_ORDER:
            with self.subTest(kind=kind):
                response = await self.client.get(f"/api/forms/{kind}")
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                fields = body.get("fields")
                self.assertIsInstance(fields, list, body)
                source = chat_write.form_fields(kind)
                self.assertEqual([f["name"] for f in fields], [f["name"] for f in source], kind)
                by_name = {f["name"]: f for f in fields}
                for src in source:
                    got = by_name[src["name"]]
                    self.assertEqual(got.get("label"), src["label"], (kind, src["name"]))
                    self.assertEqual(bool(got.get("required")), bool(src.get("required")), (kind, src["name"]))
                    if src.get("options"):
                        self.assertEqual(
                            [o["value"] for o in got.get("options") or []],
                            [o["value"] for o in src["options"]],
                            (kind, src["name"]),
                        )
                    if src.get("enum"):
                        got_enum = got.get("enum")
                        if got_enum is None:
                            got_enum = [o["value"] for o in got.get("options") or []]
                        self.assertEqual(list(got_enum), list(src["enum"]), (kind, src["name"]))
        self.assertEqual(self.db_snapshots(), before, "字段规格接口只读")

    async def test_ac2_same_samples_consistent_between_validate_spec_and_plan(self):
        cases = [
            ("org_upsert", ORG_VALID, {**ORG_VALID, "id": "Bad ID"}, "id", "org.upsert"),
            ("provider_upsert", PROVIDER_VALID, {**PROVIDER_VALID, "logo_color": "red"}, "logo_color", "provider.upsert"),
            ("endpoint_upsert", ENDPOINT_VALID, {**ENDPOINT_VALID, "priority": "10001"}, "priority", "endpoint.upsert"),
        ]
        for kind, valid, invalid, field_name, op_name in cases:
            with self.subTest(kind=kind):
                spec_resp = await self.client.get(f"/api/forms/{kind}")
                self.assertEqual(spec_resp.status_code, 200, spec_resp.text)
                fields = {f["name"]: f for f in spec_resp.json()["fields"]}
                label = fields[field_name]["label"]

                val_invalid = await self.client.post(
                    "/api/forms/validate", json={"kind": kind, "values": invalid}
                )
                val_body = self.assert_form_validation_error(val_invalid, kind)
                val_errors = {
                    (e["field"], e["label"], e["message"]) for e in val_body["errors"]
                }
                self.assertIn(field_name, {e[0] for e in val_errors})
                self.assertTrue(
                    any(e[0] == field_name and e[1] == label for e in val_errors),
                    val_errors,
                )

                plan_invalid = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [{"op": op_name}], "form": {"kind": kind, "values": invalid}},
                )
                plan_body = self.assert_form_validation_error(plan_invalid, kind)
                plan_errors = {
                    (e["field"], e["label"], e["message"]) for e in plan_body["errors"]
                }
                self.assertEqual(val_errors, plan_errors, "对话、页面与计划入口必须给出一致校验结果")

                val_ok = await self.client.post(
                    "/api/forms/validate", json={"kind": kind, "values": valid}
                )
                self.assertEqual(val_ok.status_code, 200, val_ok.text)
                self.assertIs(val_ok.json().get("ok"), True)

                plan_ok = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [{"op": op_name}], "form": {"kind": kind, "values": valid}},
                )
                self.assertEqual(plan_ok.status_code, 200, plan_ok.text)
                self.assertTrue(plan_ok.json().get("change_id"))
                self.plans.clear()
                self.run_admin.reset_mock()
                self.validate_v12_ops.reset_mock()


class AllKindsAndIndependentRoutesTests(FormParityBase):
    async def test_ac3_all_75_kinds_reject_missing_required_and_invalid_enum(self):
        no_required_kinds = {"key_create", "reload", "backup", "tracking_run", "subscription_lifecycle_run", "alert_evaluate", "usage_rebuild"}
        for kind in WRITE_KIND_ORDER:
            with self.subTest(kind=kind, step="required"):
                fields = chat_write.form_fields(kind)
                required = [f["name"] for f in fields if f.get("required")]
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": kind, "values": {}}
                )
                if required:
                    body = self.assert_form_validation_error(response, kind)
                    missing = set(required) - self.error_fields(body)
                    self.assertFalse(missing, f"{kind} 缺少必填字段错误：{sorted(missing)}")
                elif kind == "key_create":
                    body = self.assert_form_validation_error(response, kind)
                    self.assertTrue(body.get("errors"))
                else:
                    self.assertIn(kind, no_required_kinds)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIs(response.json().get("ok"), True)
            enum_fields = [f for f in chat_write.form_fields(kind) if f.get("enum")]
            for field in enum_fields:
                with self.subTest(kind=kind, step="enum", field=field["name"]):
                    response = await self.client.post(
                        "/api/forms/validate",
                        json={"kind": kind, "values": {field["name"]: "__bogus__"}},
                    )
                    body = self.assert_form_validation_error(response, kind)
                    self.assertIn(field["name"], self.error_fields(body))
        for field in chat_write.form_fields("endpoint_upsert"):
            if field.get("type") in ("select", "multiselect") and field.get("options"):
                with self.subTest(kind="endpoint_upsert", step="options", field=field["name"]):
                    response = await self.client.post(
                        "/api/forms/validate",
                        json={"kind": "endpoint_upsert", "values": {**ENDPOINT_VALID, field["name"]: "__bogus__"}},
                    )
                    body = self.assert_form_validation_error(response, "endpoint_upsert")
                    self.assertIn(field["name"], self.error_fields(body))

    async def test_ac3_independent_api_routes_reject_invalid_with_same_422_shape(self):
        cases = [
            (
                "alert_channel_upsert",
                "/api/alerts/channels",
                {"id": "Bad ID", "kind": "webhook", "name": "运维群", "config": {"url_ref": "HOOK_URL"}},
                "id",
            ),
            (
                "alert_rule_upsert",
                "/api/alerts/rules",
                {
                    "id": "Bad ID",
                    "kind": "quota_threshold",
                    "name": "配额阈值",
                    "config": {"thresholds": [50]},
                    "channel_ids": [],
                    "recipients": [],
                    "subscriber_roles": [],
                },
                "id",
            ),
            (
                "alert_silence_add",
                "/api/alerts/silences",
                {
                    "reason": "",
                    "starts_at": "2026-12-01T00:00:00Z",
                    "ends_at": "2026-12-02T00:00:00Z",
                    "kinds": [],
                },
                "reason",
            ),
            ("alert_silence_end", "/api/alerts/silences/%20/end", {}, "silence_id"),
            ("alert_event_ack", "/api/alerts/events/0/ack", {}, "event_id"),
            (
                "account_create",
                "/api/auth/accounts",
                {"login_name": "", "kind": "internal", "role": "internal_readonly"},
                "login_name",
            ),
            ("account_disable", "/api/auth/accounts/%20/disable", {}, "id"),
            ("account_enable", "/api/auth/accounts/%20/enable", {}, "id"),
            ("account_role", f"/api/auth/accounts/{self.root_id}/role", {"role": "bogus"}, "role"),
            ("account_invite", "/api/auth/accounts/%20/invite", {}, "id"),
            (
                "account_reset_password",
                "/api/auth/accounts/%20/reset-password",
                {"admin_password": "x", "new_password": "y"},
                "id",
            ),
            ("tracking_run", "/api/tracking/run", {"provider_id": "Bad ID"}, "provider_id"),
            ("tracking_proposal_ignore", "/api/tracking/proposals/p1/ignore", {"reason": ""}, "reason"),
            ("tracking_proposal_reject", "/api/tracking/proposals/p1/reject", {"reason": ""}, "reason"),
            ("cost_allocation_run", "/api/costs/allocation/run", {"period": "2026-13"}, "period"),
            ("model_sync", "/api/providers/Bad%20ID/model-sync", {}, "provider_id"),
        ]
        declared = {kind for kind, *_ in cases} | INDEPENDENT_NO_INPUT_KINDS
        self.assertEqual(declared, INDEPENDENT_KINDS)
        self.assertTrue(declared <= set(WRITE_KIND_ORDER))
        for kind, path, payload, expected_field in cases:
            with self.subTest(kind=kind, path=path):
                before = self.db_snapshots()
                response = await self.client.post(path, json=payload)
                body = self.assert_form_validation_error(response, kind)
                self.assertIn(expected_field, self.error_fields(body))
                self.assertEqual(self.db_snapshots(), before, f"{kind} 校验失败后库不能变化")
        self.assertEqual(self.plans, {})
        self.run_admin.assert_not_awaited()
        self.subscription_plan.assert_not_called()
        self.decide_proposal.assert_not_called()
        self.run_allocation.assert_not_called()
        self.tracking_runner.assert_not_called()
        self.detect_sync.assert_not_called()

    async def test_ac3_prefilled_disabled_object_and_non_form_plan_rejections_not_regressed(self):
        # 停用对象整行预填保持 enabled=false，合法提交原样通过校验且不改库
        proposed = chat_write.propose("org_upsert", {"id": "org-off"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertFalse(bool(proposed["prefill"]["enabled"]))
        enabled_field = next(f for f in proposed["form"]["fields"] if f["name"] == "enabled")
        self.assertEqual(enabled_field.get("value"), "false")
        values = {f["name"]: f.get("value", "") for f in proposed["form"]["fields"]}
        before = self.db_snapshots()
        response = await self.client.post(
            "/api/forms/validate", json={"kind": "org_upsert", "values": values}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.db_snapshots(), before)


class HistoricalGuardTests(FormParityBase):
    async def test_hist_propose_partial_draft_skips_required(self):
        # 出表单阶段（propose）保持 partial=True：草稿字段不全也能出表单
        proposed = chat_write.propose("alert_channel_upsert", {})
        self.assertTrue(proposed["ok"], proposed)
        self.assertIn("form", proposed)

    async def test_hist_validate_values_legacy_string_output(self):
        # 旧调用方仍按字符串列表消费 validate_values
        errors = chat_write.validate_values("org_upsert", {"id": "", "kind": "internal"})
        self.assertIsInstance(errors, list)
        self.assertTrue(errors)
        self.assertTrue(all(isinstance(item, str) for item in errors), errors)
        self.assertTrue(any("必填" in item for item in errors), errors)

    async def test_hist_prefill_disabled_row_keeps_disabled_in_form(self):
        proposed = chat_write.propose("org_upsert", {"id": "org-off"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertFalse(bool(proposed["prefill"]["enabled"]))
        enabled_field = next(f for f in proposed["form"]["fields"] if f["name"] == "enabled")
        self.assertEqual(enabled_field.get("value"), "false")

    async def test_hist_change_plan_existing_rejections_preserved(self):
        # 非表单 op 与既有请求体错误形状不回归
        bad_json = await self.client.post("/api/change/plan", content="not json")
        self.assertEqual(bad_json.status_code, 422)
        self.assertEqual(bad_json.json()["error"], "invalid_json")
        empty_ops = await self.client.post("/api/change/plan", json={"ops": []})
        self.assertEqual(empty_ops.status_code, 422)
        self.assertEqual(empty_ops.json()["error"], "invalid_ops")
        unknown_op = await self.client.post("/api/change/plan", json={"ops": [{"op": "bogus.op"}]})
        self.assertEqual(unknown_op.status_code, 403)
        self.assertEqual(unknown_op.json()["error"], "forbidden")
        self.assertEqual(unknown_op.json()["reason"], "unknown_op")


if __name__ == "__main__":
    unittest.main()
