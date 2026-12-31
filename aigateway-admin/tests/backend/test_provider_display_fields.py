"""议题 #202：维护接入方展示属性与排序/启停（AC-1 / AC-2 验收补测）。

覆盖：
- AC-1：页面 provider.upsert 与对话 provider_upsert 表单共用同一字段规格与校验；非法排序/
  链接/类型/图标/品牌色被拒并指出字段且零副作用；合法展示改动经确认后按输入进
  provider.upsert 并带审计上下文落库；无权限、取消均零变化；对话表单预填当前展示属性。
- AC-2：仅展示字段（reload_required=false）不触发重载与重载审计；启停/改名/停用等
  选路相关变更（reload_required=true）自动重载、失败保留「已落库、未重载」并可经
  /api/gateway/reload 重试；#243 确认卡三项门禁对 provider.upsert 同样生效。

网关侧字段落列、审计差异与重载分类由 gateway/src/admin_apply/tests/display_columns_tests.rs
的既有用例覆盖（本工作树未新建 Rust target 目录，未重复执行）。
"""

from __future__ import annotations

import copy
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
from server.chat import routes as chat_routes
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!"

VALID_DISPLAY = {
    "id": "deepseek",
    "name": "DeepSeek 备用",
    "enabled": "true",
    "logo": "sparkles",
    "logo_color": "#4d6bfe",
    "type": "custom",
    "website": "https://www.deepseek.com",
    "api_key_url": "https://platform.deepseek.com/api_keys",
    "sort_order": "5",
}

REPORT_BEFORE = {
    "id": "deepseek",
    "name": "DeepSeek 备用",
    "credential_ref": "DEEPSEEK_API_KEY",
    "enabled": True,
    "logo": "logo.svg",
    "logo_color": "#000000",
    "type": "deepseek",
    "website": "https://www.deepseek.com",
    "api_key_url": "https://platform.deepseek.com/api_keys",
    "sort_order": 1,
}
REPORT_AFTER_DISPLAY = {
    **REPORT_BEFORE,
    "logo": "sparkles",
    "logo_color": "#4d6bfe",
    "type": "custom",
    "sort_order": 5,
}


def page_op(values: dict | None = None) -> dict:
    """模拟页面 ProviderEditSheet 产出的整行 provider.upsert（保留该表单带的字段）。"""
    source = {**VALID_DISPLAY, **(values or {})}
    op: dict = {
        "op": "provider.upsert",
        "id": source["id"],
        "name": source["name"],
        "credential_ref": "DEEPSEEK_API_KEY",
        "enabled": source["enabled"] in (True, "true", "1"),
    }
    for key in ("logo", "logo_color", "type", "website", "api_key_url"):
        if source.get(key) not in (None, ""):
            op[key] = source[key]
    if source.get("sort_order") not in (None, ""):
        raw = source["sort_order"]
        op["sort_order"] = int(raw) if str(raw).lstrip("-").isdigit() else raw
    return op


def provider_report(before=None, after=None, *, reload_required=False, op="provider.upsert", changes=None, **report_extra) -> dict:
    if changes is None:
        changes = [{"op": op, "id": "deepseek", "secret": None, "before": before, "after": after}]
    return {"ok": True, "changes": changes, "reload_required": reload_required, "errors": [], **report_extra}


class ProviderDisplayFieldsTests(unittest.IsolatedAsyncioTestCase):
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
                logo TEXT, logo_color TEXT, type TEXT, website TEXT, api_key_url TEXT,
                sort_order INTEGER, credential_mode TEXT, credential_hint TEXT, credential_fingerprint TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER
            );
            INSERT INTO providers VALUES (
                'deepseek','DeepSeek 备用','DEEPSEEK_API_KEY',1,'logo.svg','#000000','deepseek',
                'https://www.deepseek.com','https://platform.deepseek.com/api_keys',1,
                'stored','sk-…abcd','fp1'
            );
            INSERT INTO endpoints VALUES (
                'deepseek-m-alpha','deepseek','deepseek-v4','anthropic_messages','deepseek-v4',
                'https://api.deepseek.com/anthropic','chat',100,1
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
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT, expires_at TEXT);
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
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

        self.role = "platform_admin"
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-202",
        }
        self.plans: dict = {}
        self.run_admin_calls: list[tuple[dict, bool]] = []
        self.plan_report: dict | None = provider_report(
            REPORT_BEFORE, REPORT_AFTER_DISPLAY, reload_required=False
        )
        self.apply_report: dict | None = copy.deepcopy(self.plan_report)
        self.run_admin = mock.AsyncMock(side_effect=self._fake_run_admin)
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 3}
        )
        self.record_reload = mock.AsyncMock()
        self.validate_v12_ops = mock.Mock(return_value=None)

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
            mock.patch.object(main, "_run_admin", new=self.run_admin),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(main.catalog_governance_module, "validate_v12_ops", self.validate_v12_ops),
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

    async def _fake_run_admin(self, doc, plan_only):
        self.run_admin_calls.append((copy.deepcopy(doc), plan_only))
        report = self.plan_report if plan_only else self.apply_report
        return 0, copy.deepcopy(report), None, None

    def set_reports(self, report: dict | None, apply_report: dict | None = None) -> None:
        self.plan_report = copy.deepcopy(report)
        self.apply_report = copy.deepcopy(report if apply_report is None else apply_report)

    def db_snapshots(self, *, include_write_confirmed: bool = True) -> dict:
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
                result[name] = {}
                for table in tables:
                    rows = conn.execute('SELECT * FROM "' + table + '" ORDER BY rowid').fetchall()
                    if not include_write_confirmed and table == "admin_auth_events":
                        rows = [row for row in rows if row[2] != "write_confirmed"]
                    result[name][table] = rows
            finally:
                conn.close()
        return result

    def assert_error_fields(self, body: dict, expected_field: str) -> dict:
        errors = {item["field"]: item for item in body.get("errors") or []}
        self.assertIn(expected_field, errors, body)
        item = errors[expected_field]
        self.assertTrue(str(item.get("label") or "").strip(), item)
        self.assertTrue(str(item.get("message") or "").strip(), item)
        return item

    async def test_ac1_validate_rejects_invalid_display_values_with_field_errors_and_zero_side_effects(self):
        invalid_cases = [
            ("sort_order", "abc"),
            ("sort_order", "1.5"),
            ("website", "http://example.com"),
            ("website", "deepseek.com"),
            ("api_key_url", "not-a-url"),
            ("api_key_url", "http://platform.deepseek.com"),
            ("type", "Bad Type!"),
            ("type", "DeepSeek"),
            ("logo", "https://cdn.example.com/logo.png"),
            ("logo_color", "blue"),
            ("logo_color", "#12345"),
        ]
        before = self.db_snapshots()
        for field, value in invalid_cases:
            with self.subTest(field=field, value=value):
                response = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "provider_upsert", "values": {**VALID_DISPLAY, field: value}},
                )
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "form_validation_failed", body)
                self.assert_error_fields(body, field)
        self.assertEqual(self.db_snapshots(), before, "校验接口不能写库")
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self.plans, {})

    async def test_ac1_two_lines_share_validation_and_reject_without_plan_or_side_effects(self):
        before = self.db_snapshots()
        for field, value in (
            ("sort_order", "abc"),
            ("website", "http://example.com"),
            ("api_key_url", "not-a-url"),
            ("type", "Bad Type!"),
            ("logo_color", "blue"),
        ):
            with self.subTest(field=field, value=value):
                values = {**VALID_DISPLAY, field: value}
                validated = await self.client.post(
                    "/api/forms/validate", json={"kind": "provider_upsert", "values": values}
                )
                self.assertEqual(validated.status_code, 422, validated.text)
                expected = self.assert_error_fields(validated.json(), field)["message"]

                # 对话线与页面线都把表单当前值随计划一并提交，走同一套字段校验与 422 形状。
                for line in ("页面线", "对话线"):
                    plan = await self.client.post(
                        "/api/change/plan",
                        json={
                            "ops": [page_op({field: value})],
                            "form": {"kind": "provider_upsert", "values": values},
                            "reason": line + "非法展示属性",
                        },
                    )
                    self.assertEqual(plan.status_code, 422, f"{line} {plan.text}")
                    body = plan.json()
                    self.assertEqual(body.get("error"), "form_validation_failed", body)
                    self.assertEqual(self.assert_error_fields(body, field)["message"], expected)
                    self.assertNotIn("change_id", body)
                    self.assertNotIn("change_token", body)
        self.assertEqual(self.db_snapshots(), before)
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self.plans, {})

    async def test_ac1_chat_form_prefills_display_values_and_spec_matches_page_fields(self):
        before = self.db_snapshots()
        spec = await self.client.get("/api/forms/provider_upsert")
        self.assertEqual(spec.status_code, 200, spec.text)
        spec_body = spec.json()
        self.assertEqual(spec_body["kind"], "provider_upsert")
        self.assertEqual(spec_body["action"], "plan_provider_upsert")
        fields = {field["name"]: field for field in spec_body["fields"]}
        for key in ("id", "name", "enabled", "logo", "logo_color", "type", "website", "api_key_url", "sort_order"):
            self.assertIn(key, fields, f"表单规格缺少字段 {key}")
            self.assertTrue(str(fields[key].get("label") or "").strip(), key)

        proposed = chat_write.propose("provider_upsert", {"id": "deepseek"})
        self.assertTrue(proposed.get("ok"), proposed)
        values = {field["name"]: field.get("value") for field in proposed["form"]["fields"]}
        self.assertEqual(values["id"], "deepseek")
        self.assertEqual(values["name"], "DeepSeek 备用")
        self.assertEqual(values["enabled"], "true")
        self.assertEqual(values["logo"], "logo.svg")
        self.assertEqual(values["logo_color"], "#000000")
        self.assertEqual(values["type"], "deepseek")
        self.assertEqual(values["website"], "https://www.deepseek.com")
        self.assertEqual(values["api_key_url"], "https://platform.deepseek.com/api_keys")
        self.assertEqual(values["sort_order"], "1")
        self.assertEqual(proposed["defaults"], {"credential_ref": "DEEPSEEK_API_KEY"})

        tool = chat_routes.run_tool("propose_provider_upsert", {"id": "deepseek"}, role="platform_admin")
        self.assertTrue(tool.get("ok"), tool)
        tool_values = {field["name"]: field.get("value") for field in tool["form"]["fields"]}
        self.assertEqual(tool_values, values)

        for role in ("cost_admin", "internal_readonly"):
            with self.subTest(role=role):
                denied = chat_routes.run_tool("propose_provider_upsert", {"id": "deepseek"}, role=role)
                self.assertFalse(denied.get("ok"), denied)
                self.assertIn("权限", denied.get("error", ""), denied)
                self.role = role
                validate = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "provider_upsert", "values": VALID_DISPLAY},
                )
                self.assertEqual(validate.status_code, 403, validate.text)
                self.assertEqual(validate.json().get("action"), "config.write", validate.text)
                read_spec = await self.client.get("/api/forms/provider_upsert")
                self.assertEqual(read_spec.status_code, 403, read_spec.text)
        self.role = "platform_admin"
        self.assertEqual(self.db_snapshots(), before, "表单规格与预填只读")
        self.run_admin.assert_not_awaited()
        self.assertEqual(self.plans, {})

    async def test_ac1_permission_denied_and_cancel_leave_zero_changes(self):
        before = self.db_snapshots()
        op = page_op()
        form = {"kind": "provider_upsert", "values": VALID_DISPLAY}

        # 管理员预览后取消（不调用 apply）：只出计划，不落库、不重载。
        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": [op], "form": form, "reason": "预览接入方展示信息后取消"},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["change_token"], body)
        self.assertIn(body["change_token"], self.plans)
        self.assertEqual([call[1] for call in self.run_admin_calls], [True], "预览只做 plan_only")
        self.assertEqual(self.db_snapshots(), before, "预览不写库")
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

        # 只读/无配置写权限账号：校验、规格、计划、应用全部被拒，零变化。
        for role in ("cost_admin", "internal_readonly"):
            self.role = role
            with self.subTest(role=role):
                plan_denied = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [op], "form": form, "reason": "无权限修改"},
                )
                self.assertEqual(plan_denied.status_code, 403, plan_denied.text)
                denied_body = plan_denied.json()
                self.assertEqual(denied_body.get("error"), "forbidden", denied_body)
                self.assertEqual(denied_body.get("action"), "config.write", denied_body)

                validate_denied = await self.client.post(
                    "/api/forms/validate", json={"kind": "provider_upsert", "values": VALID_DISPLAY}
                )
                self.assertEqual(validate_denied.status_code, 403, validate_denied.text)

                apply_denied = await self.client.post(
                    "/api/change/apply", json={"change_token": body["change_token"]}
                )
                self.assertEqual(apply_denied.status_code, 403, apply_denied.text)
                self.assertEqual(apply_denied.json().get("action"), "config.write", apply_denied.text)
        self.role = "platform_admin"
        self.assertEqual(len(self.run_admin_calls), 1, "被拒绝的计划与应用都不得执行落库")
        self.assertFalse(self.plans[body["change_token"]]["used"], "无权限应用不消耗计划")
        self.assertEqual(self.db_snapshots(), before)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

    async def test_ac1_ac2_display_only_change_applies_fields_without_reload(self):
        self.set_reports(provider_report(REPORT_BEFORE, REPORT_AFTER_DISPLAY, reload_required=False))
        before = self.db_snapshots()
        op = page_op()
        form = {"kind": "provider_upsert", "values": VALID_DISPLAY}

        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": [op], "form": form, "reason": "维护接入方展示信息"},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertIs(body["report"]["reload_required"], False, body)
        self.assertTrue(body["impact"]["available"], body["impact"])
        self.assertEqual(body["impact"]["model_groups"], ["deepseek-v4"])
        self.assertIs(body["reauth"]["required"], False)
        token = body["change_token"]
        self.assertTrue(token, "三项齐备应签发 change_token")
        self.assertIn(token, self.plans)

        self.assertEqual([call[1] for call in self.run_admin_calls], [True])
        doc, _ = self.run_admin_calls[0]
        self.assertEqual(doc["reason"], "维护接入方展示信息", "变更原因随文档进审计")
        self.assertEqual(doc["actor"], self.root_id, "计划记录已认证操作人")
        self.assertEqual(doc["source_ip"], "127.0.0.1")
        planned_op = doc["ops"][0]
        self.assertEqual(planned_op["op"], "provider.upsert")
        self.assertEqual(planned_op["name"], VALID_DISPLAY["name"])
        self.assertIs(planned_op["enabled"], True)
        self.assertEqual(planned_op["logo"], "sparkles")
        self.assertEqual(planned_op["logo_color"], "#4d6bfe")
        self.assertEqual(planned_op["type"], "custom", "模板类型按编辑结果进 provider.upsert")
        self.assertEqual(planned_op["website"], "https://www.deepseek.com")
        self.assertEqual(planned_op["api_key_url"], "https://platform.deepseek.com/api_keys")
        self.assertEqual(planned_op["sort_order"], 5)
        self.gateway_reload.assert_not_awaited()

        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertTrue(applied_body["report"]["ok"], applied_body)
        self.assertFalse(applied_body["report"]["reload_required"], applied_body)
        self.assertEqual(
            applied_body["reload"],
            {"called": False, "ok": None, "detail": None},
            "仅展示字段变更不制造多余重载",
        )
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual([call[1] for call in self.run_admin_calls], [True, False])
        applied_doc = self.run_admin_calls[1][0]
        self.assertEqual(applied_doc["ops"], doc["ops"], "应用带给网关的字段与预览一致")
        self.assertEqual(applied_doc["actor"], self.root_id)
        change = applied_body["report"]["changes"][0]
        self.assertEqual(change["op"], "provider.upsert")
        self.assertEqual(change["before"]["logo"], "logo.svg")
        self.assertEqual(change["after"]["logo"], "sparkles")
        self.assertEqual(change["after"]["logo_color"], "#4d6bfe")
        self.assertEqual(change["after"]["type"], "custom")
        self.assertEqual(change["after"]["sort_order"], 5)
        self.assertEqual(applied_body["change_id"], doc["change_id"])
        self.assertNotIn(token, self.plans)
        self.assertEqual(
            self.db_snapshots(include_write_confirmed=False),
            before,
            "管理面不直接写登记库，由网关执行落库；业务表零变化（#235 write_confirmed 确认审计除外）",
        )
        conn = sqlite3.connect(str(self.admin))
        try:
            confirmed_events = conn.execute(
                "SELECT event, method, result, detail FROM admin_auth_events WHERE event='write_confirmed' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(confirmed_events), 1, "成功应用按 #235 写一条 write_confirmed 确认审计")
        self.assertEqual(confirmed_events[0][1], "change_plan")
        self.assertEqual(confirmed_events[0][2], "success")
        self.assertIn(doc["change_id"], confirmed_events[0][3] or "")

        replay = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(len(self.run_admin_calls), 2, "重复应用不得再次落库")

    async def test_ac2_enabled_renamed_and_disable_changes_require_reload_and_auto_reload(self):
        cases = [
            (
                "enabled_off",
                page_op({"enabled": "false"}),
                {"kind": "provider_upsert", "values": {**VALID_DISPLAY, "enabled": "false"}},
                REPORT_BEFORE,
                {**REPORT_BEFORE, "enabled": False},
            ),
            (
                "renamed",
                page_op({"name": "DeepSeek 新名"}),
                {"kind": "provider_upsert", "values": {**VALID_DISPLAY, "name": "DeepSeek 新名"}},
                REPORT_BEFORE,
                {**REPORT_BEFORE, "name": "DeepSeek 新名"},
            ),
            (
                "provider_disable",
                {"op": "provider.disable", "id": "deepseek"},
                {"kind": "provider_disable", "values": {"id": "deepseek"}},
                REPORT_BEFORE,
                {**REPORT_BEFORE, "enabled": False},
            ),
        ]
        for label, op, form, before_row, after_row in cases:
            with self.subTest(case=label):
                self.plans.clear()
                self.run_admin_calls.clear()
                self.gateway_reload.reset_mock()
                self.record_reload.reset_mock()
                self.set_reports(
                    provider_report(
                        before_row,
                        after_row,
                        reload_required=True,
                        op=op["op"],
                    )
                )
                plan = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [op], "form": form, "reason": "选路相关变更 " + label},
                )
                self.assertEqual(plan.status_code, 200, plan.text)
                plan_body = plan.json()
                self.assertIs(plan_body["report"]["reload_required"], True, plan_body)
                self.assertTrue(plan_body["impact"]["available"], plan_body["impact"])
                token = plan_body["change_token"]
                self.assertTrue(token, "三项齐备应签发 change_token")
                self.gateway_reload.assert_not_awaited()

                applied = await self.client.post("/api/change/apply", json={"change_token": token})
                self.assertEqual(applied.status_code, 200, applied.text)
                applied_body = applied.json()
                self.assertEqual(applied_body["exit_code"], 0)
                self.assertTrue(applied_body["report"]["ok"], applied_body)
                self.assertEqual(
                    applied_body["reload"],
                    {"called": True, "ok": True, "detail": None, "endpoint_count": 3},
                    "选路相关变更应用后自动重载",
                )
                self.gateway_reload.assert_awaited_once()
                self.record_reload.assert_awaited_once()
                args = self.record_reload.await_args.args
                self.assertEqual(args[1], {"called": True, "ok": True, "detail": None, "endpoint_count": 3})
                self.assertEqual(args[2], applied_body["change_id"], "重载审计关联本次变更号")
                if label == "enabled_off":
                    self.assertIs(op["enabled"], False)
                    self.assertIs(applied_body["report"]["changes"][0]["after"]["enabled"], False)

    async def test_ac2_reload_failure_keeps_persisted_result_and_retry_recovers(self):
        failure = {"called": True, "ok": False, "detail": "gateway_unreachable: ConnectError"}
        self.gateway_reload.return_value = failure
        self.set_reports(
            provider_report(
                REPORT_BEFORE,
                {**REPORT_BEFORE, "enabled": False},
                reload_required=True,
            )
        )
        plan = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [page_op({"enabled": "false"})],
                "form": {"kind": "provider_upsert", "values": {**VALID_DISPLAY, "enabled": "false"}},
                "reason": "停用接入方",
            },
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)

        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0, "落库成功不因重载失败而改写")
        self.assertTrue(body["report"]["ok"])
        self.assertEqual(body["reload"], failure, "重载失败如实分开返回")
        self.record_reload.assert_awaited_once()
        self.assertEqual(self.record_reload.await_args.args[1], failure)
        self.assertEqual(self.record_reload.await_args.args[2], body["change_id"])
        replay = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(replay.status_code, 422, "已落库的计划不得重复应用")

        # 失败后由待重载页/结果卡重试：走 /api/gateway/reload，成功后记第二次成功重载审计。
        reload_response = JSONResponse(
            {
                "reloaded": True,
                "endpoint_count": 3,
                "content_hash": "hash-202",
                "loaded_at": "2026-12-31T00:00:00Z",
                "group_count": 1,
            }
        )
        preview = await self.client.post(
            "/api/confirm/preview", json={"kind": "reload", "target": "gateway"}
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        confirm_token = preview.json().get("confirm_token")
        self.assertTrue(confirm_token, "重试重载前须先预览取得一次性确认令牌")
        forward = mock.AsyncMock(return_value=reload_response)
        with mock.patch.object(main, "_forward", new=forward):
            retried = await self.client.post(
                "/api/gateway/reload", headers={"X-Confirm-Token": confirm_token}
            )
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["endpoint_count"], 3)
        self.assertEqual(self.record_reload.await_count, 2)
        second = self.record_reload.await_args_list[1]
        self.assertEqual(second.args[1], {"ok": True, "endpoint_count": 3})
        self.assertIsNone(second.args[2], "手动/重试重载不绑变更号")
        self.assertEqual(second.kwargs.get("actor"), self.root_id)

        # 重载后待重载页读取的网关快照返回已同步。
        snapshot = JSONResponse(
            {
                "registry_loaded": True,
                "in_sync": True,
                "endpoint_count": 3,
                "content_hash": "hash-202",
                "loaded_at": "2026-12-31T00:00:00Z",
            }
        )
        status_forward = mock.AsyncMock(return_value=snapshot)
        with mock.patch.object(main, "_forward", new=status_forward):
            status = await self.client.get("/api/gateway/status")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertIs(status.json()["in_sync"], True)
        self.assertEqual(status_forward.await_args.args[1], "/admin/snapshot")

    async def test_ac2_confirm_card_three_items_gate_for_provider_changes(self):
        op = page_op()
        form = {"kind": "provider_upsert", "values": VALID_DISPLAY}

        # 1) 改了什么缺失（changes 为空）：不签发 change_token、不写计划表、不给应用。
        self.set_reports(provider_report(changes=[], reload_required=False))
        empty_plan = await self.client.post(
            "/api/change/plan", json={"ops": [op], "form": form, "reason": "空改动"}
        )
        self.assertEqual(empty_plan.status_code, 200, empty_plan.text)
        empty_body = empty_plan.json()
        self.assertTrue(empty_body["report"]["ok"])
        self.assertIsNone(empty_body["change_token"], "changes 为空不得签发 change_token")
        self.assertEqual(self.plans, {})
        forged = await self.client.post("/api/change/apply", json={"change_token": ""})
        self.assertEqual(forged.status_code, 422, forged.text)
        self.assertEqual(forged.json()["error"], "change_token_invalid")
        self.assertEqual([call[1] for call in self.run_admin_calls], [True], "被拒绝的应用不得落库")

        # 2) 影响面算不出来（未接用量库）：同样不签发。
        self.plans.clear()
        self.run_admin_calls.clear()
        self.set_reports(provider_report(REPORT_BEFORE, REPORT_AFTER_DISPLAY, reload_required=False))
        with mock.patch.object(main, "USAGE_DB", ""):
            blocked = await self.client.post(
                "/api/change/plan", json={"ops": [op], "form": form, "reason": "影响面不可用"}
            )
        self.assertEqual(blocked.status_code, 200, blocked.text)
        blocked_body = blocked.json()
        self.assertFalse(blocked_body["impact"]["available"], blocked_body["impact"])
        self.assertEqual(blocked_body["impact"]["reason"], "usage_db_not_configured")
        self.assertIsNone(blocked_body["change_token"], "影响面不可用不得签发 change_token")
        self.assertEqual(self.plans, {})

        # 3) 是否需要重载缺失或不是布尔：不签发。
        for label, extra in (
            ("missing", {}),
            ("null", {"reload_required": None}),
            ("string", {"reload_required": "false"}),
            ("number", {"reload_required": 0}),
        ):
            with self.subTest(reload_required=label):
                self.plans.clear()
                report = provider_report(REPORT_BEFORE, REPORT_AFTER_DISPLAY)
                report.pop("reload_required")
                report.update(extra)
                self.set_reports(report)
                response = await self.client.post(
                    "/api/change/plan", json={"ops": [op], "form": form, "reason": "缺重载项"}
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body["report"]["ok"])
                self.assertIsNone(body["change_token"], f"reload_required={label} 时不得签发")
                self.assertEqual(self.plans, {})

        # 4) 三项齐备：签发并按展示字段变更落库（不重载）。
        self.plans.clear()
        self.run_admin_calls.clear()
        self.gateway_reload.reset_mock()
        self.record_reload.reset_mock()
        self.set_reports(provider_report(REPORT_BEFORE, REPORT_AFTER_DISPLAY, reload_required=False))
        ready = await self.client.post(
            "/api/change/plan", json={"ops": [op], "form": form, "reason": "三项齐备"}
        )
        self.assertEqual(ready.status_code, 200, ready.text)
        ready_body = ready.json()
        self.assertTrue(
            {"change_id", "report", "impact", "exit_code", "change_token", "reauth"} <= set(ready_body),
            ready_body,
        )
        self.assertTrue(ready_body["report"]["ok"])
        self.assertIsInstance(ready_body["report"]["reload_required"], bool)
        self.assertTrue(ready_body["report"]["changes"])
        self.assertTrue(ready_body["impact"]["available"])
        token = ready_body["change_token"]
        self.assertTrue(token)
        self.assertIn(token, self.plans)
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(applied.json()["reload"]["called"], False)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
