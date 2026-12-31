"""#196 接入方图标与品牌色：两线表单/校验/落库展示/清空回落/权限/免重载单测。

覆盖：
- AC-1：页面与对话共用 logo / logo_color 字段定义与 /api/forms/validate 校验；合法值可提交，
  非法图标名/品牌色按字段报错且零写入；对话预填当前值；变更计划带表单声明时与校验接口同结果且只读；
  /api/providers 列表带出保存的图标与品牌色。
- AC-2：未设置时列表接口仍返回字段（null）不报错、老库缺列时不带键；对话清空不带字段；
  无 config.write 权限的账号两线均被拒且零变化；只改展示字段免重载由数据面测试覆盖。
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
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import validation as chat_validation
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!"

PROVIDER_VALUES = {
    "id": "deepseek",
    "name": "DeepSeek",
    "enabled": "true",
    "logo": "sparkles",
    "logo_color": "#4D6BFE",
}


def _registry_schema(path: Path, *, with_display: bool = True) -> None:
    conn = sqlite3.connect(path)
    columns = (
        "logo TEXT, logo_color TEXT, type TEXT, website TEXT, api_key_url TEXT, sort_order INTEGER"
        if with_display
        else "type TEXT"
    )
    conn.executescript(
        f"""
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE providers (
            id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER, {columns}
        );
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER
        );
        """
    )
    if with_display:
        conn.execute(
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,"
            "'sparkles','#1f5fa8','deepseek','https://www.deepseek.com',"
            "'https://platform.deepseek.com/api_keys',10)"
        )
        conn.execute(
            "INSERT INTO providers VALUES ('legacy','Legacy Provider','LEGACY_API_KEY',1,"
            "NULL,NULL,'custom','','',NULL)"
        )
    else:
        conn.execute(
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek')"
        )
    conn.commit()
    conn.close()


class ProviderIconColorFormTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        _registry_schema(self.registry)
        for path, ddl in (
            (self.keys, "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"),
            (self.usage, "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"),
        ):
            conn = sqlite3.connect(path)
            conn.executescript(ddl)
            conn.commit()
            conn.close()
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

    def _registry_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.registry)
        try:
            return conn.execute(
                "SELECT id, name, logo, logo_color FROM providers ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def test_ac1_chat_form_spec_prefill_exposes_logo_and_color_without_write(self):
        fields = {field["name"]: field for field in chat_write.form_fields("provider_upsert")}
        self.assertIn("logo", fields)
        self.assertIn("logo_color", fields)
        self.assertIn("图标名", fields["logo"]["label"])
        self.assertIn("品牌色", fields["logo_color"]["label"])
        self.assertIn("sparkles", fields["logo"].get("placeholder", ""))
        self.assertIn("#1f5fa8", fields["logo_color"].get("placeholder", ""))

        before = self._registry_rows()
        proposed = chat_write.propose("provider_upsert", {"id": "deepseek"})
        self.assertTrue(proposed.get("ok"), proposed)
        values = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
        self.assertEqual(values["logo"], "sparkles")
        self.assertEqual(values["logo_color"], "#1f5fa8")
        self.assertEqual(proposed["prefill"]["logo"], "sparkles")
        self.assertEqual(proposed["prefill"]["logo_color"], "#1f5fa8")

        blocks, diagnostics = chat_a2ui.blocks_for_tool("propose_provider_upsert", proposed, "t0")
        self.assertEqual(diagnostics, [])
        block_fields = {field["name"]: field for field in blocks[0]["fields"]}
        self.assertEqual(block_fields["logo"].get("value"), "sparkles")
        self.assertEqual(block_fields["logo_color"].get("value"), "#1f5fa8")

        legacy = chat_write.propose("provider_upsert", {"id": "legacy"})
        self.assertTrue(legacy.get("ok"), legacy)
        legacy_values = {field["name"]: field.get("value") for field in legacy["form"]["fields"]}
        self.assertIn(legacy_values["logo"], (None, ""), "库内未设置图标时表单不预填非法值")
        self.assertIn(legacy_values["logo_color"], (None, ""), "库内未设置品牌色时表单不预填非法值")

        blank = chat_write.propose("provider_upsert", {})
        self.assertTrue(blank.get("ok"), blank)
        blank_values = {field["name"]: field.get("value") for field in blank["form"]["fields"]}
        self.assertEqual(blank_values["logo"], "")
        self.assertEqual(blank_values["logo_color"], "")

        self.assertEqual(self._registry_rows(), before, "出表单/预填只读，不写库")

    def test_ac1_validation_rejects_bad_logo_and_color_with_field_errors(self):
        valid = {**PROVIDER_VALUES}
        self.assertEqual(
            chat_validation.validate_detailed("provider_upsert", valid, chat_write.WRITE_KINDS), []
        )
        self.assertEqual(chat_write.validate_values("provider_upsert", valid), [])
        self.assertEqual(
            chat_write.validate_values(
                "provider_upsert", {**PROVIDER_VALUES, "logo": "", "logo_color": ""}
            ),
            [],
            "空图标与空品牌色允许（未设置/清空）",
        )

        for bad_logo in ("https://cdn.example.com/a.png", "Sparkles", "spark les", "图标"):
            with self.subTest(logo=bad_logo):
                errors = chat_validation.validate_detailed(
                    "provider_upsert", {**PROVIDER_VALUES, "logo": bad_logo}, chat_write.WRITE_KINDS
                )
                self.assertEqual([item["field"] for item in errors], ["logo"])
                self.assertIn("图标名", errors[0]["label"])
                self.assertIn("图标名 非法", errors[0]["message"])

        for bad_color in ("red", "#12345", "#1234567", "#ZZZZZZ", "url(javascript:alert(1))"):
            with self.subTest(color=bad_color):
                errors = chat_validation.validate_detailed(
                    "provider_upsert", {**PROVIDER_VALUES, "logo_color": bad_color}, chat_write.WRITE_KINDS
                )
                self.assertEqual([item["field"] for item in errors], ["logo_color"])
                self.assertIn("品牌色", errors[0]["label"])
                self.assertIn("#RRGGBB", errors[0]["message"])

    def test_ac2_chat_tool_visibility_and_permission_follow_config_write(self):
        self.assertEqual(perm.WRITE_KIND_ACTIONS["provider_upsert"], "config.write")
        self.assertEqual(perm.action_for_op("provider.upsert"), "config.write")
        for role in ("platform_admin", "ops"):
            self.assertTrue(perm.evaluate(role, "config.write").allowed, role)
        for role in ("cost_admin", "internal_readonly", "internal_member", "org_admin", "org_member", "machine"):
            self.assertFalse(perm.evaluate(role, "config.write").allowed, role)

        def schema_names(role: str) -> set[str]:
            return {item["function"]["name"] for item in chat_routes._tool_schemas(role)}

        for role in ("platform_admin", "ops"):
            self.assertIn("propose_provider_upsert", schema_names(role), role)
            result = chat_routes.run_tool("propose_provider_upsert", {"id": "deepseek"}, role=role)
            self.assertTrue(result.get("ok"), (role, result))
            values = {field["name"]: field.get("value") for field in result["form"]["fields"]}
            self.assertEqual(values["logo"], "sparkles")
            self.assertEqual(values["logo_color"], "#1f5fa8")
        for role in ("cost_admin", "internal_readonly"):
            self.assertNotIn("propose_provider_upsert", schema_names(role), role)
            denied = chat_routes.run_tool("propose_provider_upsert", {"id": "deepseek"}, role=role)
            self.assertFalse(denied.get("ok"), (role, denied))
            self.assertIn("权限", denied.get("error", ""), (role, denied))


class ProviderIconColorRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.old_registry = root / "old_reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.permission_store = PermissionStore(self.admin)
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = account["id"]
        self.permission_store.set_role(self.root_id, "platform_admin", updated_by="test")
        _registry_schema(self.registry)
        _registry_schema(self.old_registry, with_display=False)
        for path, ddl in (
            (self.keys, "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"),
            (self.usage, "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"),
        ):
            conn = sqlite3.connect(path)
            conn.executescript(ddl)
            conn.commit()
            conn.close()

        self.role = "platform_admin"
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-196",
        }
        self.plans: dict = {}
        self.run_admin = mock.AsyncMock(
            return_value=(
                0,
                {
                    "ok": True,
                    "changes": [
                        {
                            "op": "provider.upsert",
                            "id": "deepseek",
                            "before": {"id": "deepseek", "name": "DeepSeek", "enabled": True, "logo": "sparkles"},
                            "after": {
                                "id": "deepseek",
                                "name": "DeepSeek",
                                "enabled": True,
                                "logo": "sparkles",
                                "logo_color": "#4D6BFE",
                            },
                        }
                    ],
                    "reload_required": False,
                },
                None,
                None,
            )
        )
        self.validate_v12_ops = mock.Mock(return_value=None)
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id: self.role),
            mock.patch.object(main, "_run_admin", self.run_admin),
            mock.patch.object(main, "_gateway_reload", mock.AsyncMock(return_value={"called": True, "ok": True})),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(main, "_estimate_impact", mock.Mock(return_value={"available": True, "reason": None, "model_groups": ["deepseek-flash"], "organizations": [], "keys": 0, "calls": 0, "window_days": 30})),
            mock.patch.object(main.catalog_governance_module, "validate_v12_ops", self.validate_v12_ops),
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

    def db_snapshot(self) -> dict:
        result = {}
        for name, path in (("admin", self.admin), ("registry", self.registry), ("keys", self.keys), ("usage", self.usage)):
            conn = sqlite3.connect(str(path))
            try:
                tables = [
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                ]
                result[name] = {table: conn.execute('SELECT * FROM "' + table + '" ORDER BY rowid').fetchall() for table in tables}
            finally:
                conn.close()
        return result

    async def test_ac1_form_spec_and_validate_endpoint_reject_bad_fields_without_write(self):
        spec = await self.client.get("/api/forms/provider_upsert")
        self.assertEqual(spec.status_code, 200, spec.text)
        fields = {field["name"]: field for field in spec.json()["fields"]}
        self.assertIn("logo", fields)
        self.assertIn("logo_color", fields)
        self.assertIn("图标名", fields["logo"]["label"])
        self.assertIn("品牌色", fields["logo_color"]["label"])

        before = self.db_snapshot()
        valid = await self.client.post(
            "/api/forms/validate", json={"kind": "provider_upsert", "values": PROVIDER_VALUES}
        )
        self.assertEqual(valid.status_code, 200, valid.text)
        self.assertIs(valid.json().get("ok"), True)

        bad_cases = [
            ({**PROVIDER_VALUES, "logo": "https://cdn.example.com/a.png"}, "logo", "图标名"),
            ({**PROVIDER_VALUES, "logo": "Sparkles"}, "logo", "图标名"),
            ({**PROVIDER_VALUES, "logo_color": "red"}, "logo_color", "品牌色"),
            ({**PROVIDER_VALUES, "logo_color": "#12345"}, "logo_color", "品牌色"),
            ({**PROVIDER_VALUES, "logo_color": "url(javascript:alert(1))"}, "logo_color", "品牌色"),
        ]
        for values, field_name, label_part in bad_cases:
            with self.subTest(values=values):
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": "provider_upsert", "values": values}
                )
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "form_validation_failed", body)
                errors = body.get("errors") or []
                self.assertEqual([item["field"] for item in errors], [field_name], body)
                self.assertIn(label_part, errors[0]["label"])
                self.assertEqual(errors[0]["label"], fields[field_name]["label"])

        self.assertEqual(self.db_snapshot(), before, "校验接口只读，非法输入零变化")
        self.assertEqual(self.plans, {})
        self.run_admin.assert_not_awaited()

    async def test_ac1_plan_form_validation_matches_validate_endpoint_and_plan_is_readonly(self):
        ops = [
            {
                "op": "provider.upsert",
                "id": "deepseek",
                "name": "DeepSeek",
                "credential_ref": "DEEPSEEK_API_KEY",
                "enabled": True,
                "logo": "sparkles",
                "logo_color": "#4D6BFE",
            }
        ]
        for bad in (
            {**PROVIDER_VALUES, "logo": "https://cdn.example.com/a.png"},
            {**PROVIDER_VALUES, "logo_color": "red"},
        ):
            with self.subTest(values=bad):
                validate_resp = await self.client.post(
                    "/api/forms/validate", json={"kind": "provider_upsert", "values": bad}
                )
                plan_resp = await self.client.post(
                    "/api/change/plan",
                    json={"ops": ops, "form": {"kind": "provider_upsert", "values": bad}},
                )
                self.assertEqual(validate_resp.status_code, 422, validate_resp.text)
                self.assertEqual(plan_resp.status_code, 422, plan_resp.text)
                self.assertEqual(
                    plan_resp.json().get("errors"),
                    validate_resp.json().get("errors"),
                    "对话、页面与计划入口必须给出一致字段错误",
                )
                self.assertEqual(self.plans, {}, "被拒计划不产生可应用 token")
                self.run_admin.assert_not_awaited()

        before = self.db_snapshot()
        planned = await self.client.post(
            "/api/change/plan",
            json={"ops": ops, "form": {"kind": "provider_upsert", "values": PROVIDER_VALUES}},
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"])
        self.assertFalse(body["report"]["reload_required"], "只改展示字段不要求重载")
        self.assertTrue(body["change_token"])
        self.run_admin.assert_awaited_once()
        self.assertEqual(self.db_snapshot(), before, "预览计划只读，取消或不应用时零变化")
        self.assertIs(self.plans[body["change_token"]]["used"], False)

    async def test_ac2_provider_list_exposes_saved_icon_color_and_old_schema_omits_keys(self):
        listed = await self.client.get("/api/providers")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["providers"]}
        self.assertEqual(rows["deepseek"]["logo"], "sparkles")
        self.assertEqual(rows["deepseek"]["logo_color"], "#1f5fa8")
        self.assertIn("logo", rows["legacy"])
        self.assertIn("logo_color", rows["legacy"])
        self.assertIsNone(rows["legacy"]["logo"], "未设置图标返回 null，前端回落默认样式")
        self.assertIsNone(rows["legacy"]["logo_color"], "未设置品牌色返回 null，前端回落默认样式")

        with mock.patch.object(main, "REGISTRY_DB", str(self.old_registry)):
            old = await self.client.get("/api/providers")
        self.assertEqual(old.status_code, 200, old.text)
        old_row = old.json()["providers"][0]
        self.assertNotIn("logo", old_row, "老库缺列时不带键，不让列表报错")
        self.assertNotIn("logo_color", old_row, "老库缺列时不带键，不让列表报错")

    async def test_ac2_no_permission_rejected_on_page_validate_and_plan_with_zero_change(self):
        self.role = "cost_admin"
        before = self.db_snapshot()
        ops = [
            {
                "op": "provider.upsert",
                "id": "deepseek",
                "name": "DeepSeek",
                "credential_ref": "DEEPSEEK_API_KEY",
                "enabled": True,
                "logo": "sparkles",
                "logo_color": "#4D6BFE",
            }
        ]
        for method, path, payload in (
            ("GET", "/api/forms/provider_upsert", None),
            ("POST", "/api/forms/validate", {"kind": "provider_upsert", "values": PROVIDER_VALUES}),
            (
                "POST",
                "/api/change/plan",
                {"ops": ops, "form": {"kind": "provider_upsert", "values": PROVIDER_VALUES}},
            ),
        ):
            with self.subTest(path=path):
                response = await (
                    self.client.post(path, json=payload) if method == "POST" else self.client.get(path)
                )
                self.assertEqual(response.status_code, 403, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "forbidden", body)
                self.assertEqual(body.get("action"), "config.write", body)
        self.assertEqual(self.db_snapshot(), before, "无权限两线均被拒且零变化")
        self.assertEqual(self.plans, {})
        self.run_admin.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
