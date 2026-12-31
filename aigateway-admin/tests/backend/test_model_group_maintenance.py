"""议题 #76：模型组属性与对外发布矩阵维护（页面线与对话线）双线验收。

覆盖 AC-1 与 AC-3 的管理面接口口径：
- AC-1：治理页模型组操作与 ChatUI 模型组写表单（同一 `model_group.upsert` 操作与同一
  `/api/change/plan` → 二次验证 → `/api/change/apply`）出确认卡、影响面可直接计算、确认后
  落库并自动重载记审计；取消确认零变化；无权限账号被拒；新建/修改前后由网关计划给
  `report.changes[0].before/after`（新建 before=null 与真实落库由网关单测覆盖）。
- AC-3：非法字段（空名称、非法上下文/输出上限、非法可见组织等）在两线被同一服务端校验
  拒绝并指出字段与原因，不生成计划/不落库/不重载；修正后合法模型组变更可确认；
  模型组影响面恒可用，公共确认卡「影响面不可用」门禁由其他操作验证（不签发 token、
  直接 apply 422），沿用 #243 三项门禁与重载结果。
"""

from __future__ import annotations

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

VALID_GROUP_OP = {
    "op": "model_group.upsert",
    "id": "m-alpha",
    "display_name": "Alpha 新名",
    "description": "新说明",
    "published": True,
    "sort_strategy": "alphabetical",
    "sort_order": 10,
    "default_context_window": 128000,
    "default_max_output_tokens": 8192,
    "visibility_mode": "selected",
    "visible_orgs": ["org-a"],
}

VALID_GROUP_VALUES = {
    "id": "m-alpha",
    "display_name": "Alpha 新名",
    "description": "新说明",
    "published": "true",
    "sort_strategy": "alphabetical",
    "sort_order": "10",
    "default_context_window": "128000",
    "default_max_output_tokens": "8192",
    "visibility_mode": "selected",
    "visible_orgs": "org-a",
}

VALID_GROUP_BASE_OP = {
    "op": "model_group.upsert",
    "id": "m-alpha",
    "display_name": "Alpha",
    "description": "说明",
    "published": True,
    "sort_strategy": "priority",
    "sort_order": 10,
    "default_context_window": 128000,
    "default_max_output_tokens": 8192,
    "visibility_mode": "all",
    "visible_orgs": [],
}

VALID_GROUP_BASE_VALUES = {
    "id": "m-alpha",
    "display_name": "Alpha",
    "description": "说明",
    "published": "true",
    "sort_strategy": "priority",
    "sort_order": "10",
    "default_context_window": "128000",
    "default_max_output_tokens": "8192",
    "visibility_mode": "all",
    "visible_orgs": "",
}

GROUP_BEFORE = {
    "id": "m-alpha",
    "display_name": "Alpha",
    "description": "说明",
    "published": False,
    "default_context_window": 64000,
    "default_max_output_tokens": 4096,
    "sort_strategy": "priority",
    "sort_order": 1,
    "visibility_mode": "all",
    "visible_orgs": [],
}

GROUP_AFTER = {
    "id": "m-alpha",
    "display_name": "Alpha 新名",
    "description": "新说明",
    "published": True,
    "default_context_window": 128000,
    "default_max_output_tokens": 8192,
    "sort_strategy": "alphabetical",
    "sort_order": 10,
    "visibility_mode": "selected",
    "visible_orgs": ["org-a"],
}


def group_change(before=GROUP_BEFORE, after=GROUP_AFTER):
    return {"op": "model_group.upsert", "id": "m-alpha", "before": before, "after": after}


class ModelGroupMaintenanceTests(unittest.IsolatedAsyncioTestCase):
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
        reader_acc, reader_invite = self.store.create_account("reader", "internal", "Reader", created_by=self.root_id)
        self.store.accept_invite(reader_invite["token"], PASSWORD)
        self.reader_id = reader_acc["id"]
        self.perm.set_role(self.reader_id, "internal_readonly", updated_by="test")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT,"
            " published INTEGER, default_context_window INTEGER, default_max_output_tokens INTEGER,"
            " sort_strategy TEXT, sort_order INTEGER);"
            "CREATE TABLE model_group_visibility (model_group_id TEXT, org_id TEXT);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
            "INSERT INTO model_groups VALUES ('m-alpha','Alpha','说明',0,64000,4096,'priority',1);"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "INSERT INTO organizations VALUES ('org-a','internal',1,'研发部');"
            "INSERT INTO organizations VALUES ('org-off','internal',0,'停用组织');"
            "INSERT INTO virtual_keys VALUES ('k1',1);"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT,"
            " application_id TEXT, virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,"
            " status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER,"
            " tokens_out INTEGER, cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit(); conn.close()

        self.ctx = self._ctx(self.root_id, "root", "Root")
        self.reader_ctx = self._ctx(self.reader_id, "reader", "Reader")
        self.run_admin_calls = []
        self.plan_changes = [group_change()]
        self.apply_changes = [group_change()]
        self.plan_reload_required = True
        self.apply_reload_required = True
        self.reload_result = {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append((doc, plan_only))
            if plan_only:
                report = {
                    "ok": True,
                    "changes": self.plan_changes,
                    "reload_required": self.plan_reload_required,
                }
            else:
                report = {
                    "ok": True,
                    "changes": self.apply_changes,
                    "reload_required": self.apply_reload_required,
                }
            return 0, report, None, None

        async def fake_gateway_reload():
            return dict(self.reload_result)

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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id: self.perm.get_role(account_id)),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(60, 10, 300)),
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

    def _ctx(self, account_id: str, login_name: str, display_name: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login_name,
            "display_name": display_name,
            "kind": "internal",
            "session_id": "sess-1",
        }

    def db_snapshot(self) -> dict:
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
                result[name] = {
                    table: [tuple(row) for row in conn.execute('SELECT * FROM "' + table + '" ORDER BY rowid')]
                    for table in tables
                }
            finally:
                conn.close()
        return result

    async def plan(self, op, *, values=None, form=True, reason="维护模型组"):
        body = {"ops": [op], "reason": reason}
        if form:
            body["form"] = {"kind": "model_group_upsert", "values": values if values is not None else VALID_GROUP_VALUES}
        return await self.client.post("/api/change/plan", json=body)

    async def reauth(self, change_token: str):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": PASSWORD}
        )

    async def apply(self, change_token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": change_token}, headers=headers
        )

    # ── AC-1 ────────────────────────────────────────────────────────────────

    async def test_ac1_page_and_chat_lines_share_model_group_plan_apply_and_reload_audit(self):
        page = await self.plan(VALID_GROUP_OP, form=False)
        self.assertEqual(page.status_code, 200, page.text)
        page_body = page.json()
        self.assertTrue(page_body["report"]["ok"])
        self.assertEqual(page_body["report"]["changes"], [group_change()])
        self.assertTrue(page_body["report"]["reload_required"])
        self.assertTrue(page_body["impact"]["available"])
        self.assertEqual(page_body["impact"]["model_groups"], [], "模型组变更不伪造受影响模型组列表")
        self.assertEqual(page_body["impact"]["organizations"], [], "模型组变更不伪造受影响组织")
        self.assertEqual(page_body["impact"]["keys"], 0, "模型组变更不伪造受影响密钥数量")
        self.assertTrue(page_body["reauth"]["required"])
        self.assertEqual(page_body["reauth"]["ops"], ["model_group.upsert"])
        page_token = page_body["change_token"]
        self.assertTrue(page_token, "模型组变更三项齐备应签发 change_token")

        chat = await self.plan(VALID_GROUP_OP, values=VALID_GROUP_VALUES, form=True)
        self.assertEqual(chat.status_code, 200, chat.text)
        chat_body = chat.json()
        self.assertTrue(chat_body["report"]["ok"])
        self.assertTrue(chat_body["impact"]["available"])
        self.assertEqual(chat_body["impact"]["model_groups"], [])
        self.assertEqual(chat_body["impact"]["organizations"], [])
        self.assertEqual(chat_body["impact"]["keys"], 0)
        self.assertTrue(chat_body["reauth"]["required"])
        self.assertTrue(chat_body["change_token"], "对话线模型组写表单应签发 change_token")

        plan_calls = [doc for doc, plan_only in self.run_admin_calls if plan_only]
        self.assertEqual(len(plan_calls), 2)
        self.assertEqual(plan_calls[0]["ops"], [VALID_GROUP_OP], "页面线模型组操作原样进入计划")
        self.assertEqual(plan_calls[1]["ops"], [VALID_GROUP_OP], "对话线模型组操作原样进入计划")
        self.assertEqual(plan_calls[0]["reason"], "维护模型组")
        self.assertEqual(plan_calls[1]["reason"], "维护模型组")

        issued = await self.reauth(page_token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        applied = await self.apply(page_token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(body["reload"], self.reload_result, "模型组变更应用后自动重载")
        self.assertNotIn(page_token, main._plans, "计划应用后消耗")
        self.record_reload.assert_awaited_once()
        self.assertEqual(self.record_reload.await_args.args[1], self.reload_result)
        self.assertEqual(self.record_reload.await_args.args[2], body["change_id"])
        apply_calls = [doc for doc, plan_only in self.run_admin_calls if not plan_only]
        self.assertEqual(len(apply_calls), 1)
        apply_doc = apply_calls[0]
        self.assertEqual(apply_doc["ops"], [VALID_GROUP_OP])
        self.assertEqual(apply_doc["actor"], self.root_id)
        self.assertEqual(apply_doc["reason"], "维护模型组")
        self.assertTrue(apply_doc["change_id"], "落库与审计沿用同一变更号")

        # 仅属性变更：网关报告 before/after 无发布/可见差异时仍按模型组影响面直接可用
        attribute_before = dict(GROUP_BEFORE, published=True, visibility_mode="all", visible_orgs=[])
        attribute_after = dict(attribute_before, display_name="Alpha 属性", description="属性说明", sort_order=20)
        self.plan_changes = [group_change(attribute_before, attribute_after)]
        attribute = await self.plan(VALID_GROUP_OP, form=False, reason="只改属性")
        self.assertEqual(attribute.status_code, 200, attribute.text)
        attr_body = attribute.json()
        self.assertTrue(attr_body["impact"]["available"])
        self.assertEqual(attr_body["impact"]["model_groups"], [])
        self.assertEqual(attr_body["report"]["changes"][0]["before"]["published"], True)
        self.assertEqual(attr_body["report"]["changes"][0]["after"]["display_name"], "Alpha 属性")
        self.assertTrue(attr_body["change_token"])

    async def test_ac1_cancel_before_apply_leaves_zero_changes(self):
        before = self.db_snapshot()
        response = await self.plan(VALID_GROUP_OP, form=False)
        self.assertEqual(response.status_code, 200, response.text)
        token = response.json()["change_token"]
        self.assertTrue(token)
        # 取消 = 不调用 apply：库、审计与重载均无变化，计划未被消耗。
        self.assertEqual(self.db_snapshot(), before, "取消确认不得落库")
        self.assertEqual([plan_only for _, plan_only in self.run_admin_calls], [True])
        self.assertIs(main._plans[token]["used"], False)
        self.record_reload.assert_not_awaited()

    async def test_ac1_model_group_write_rejected_without_permission(self):
        self.ctx = self.reader_ctx
        page = await self.plan(VALID_GROUP_OP, form=False)
        self.assertEqual(page.status_code, 403, page.text)
        self.assertEqual(page.json().get("action"), "model_catalog.write")
        chat = await self.plan(VALID_GROUP_OP, values=VALID_GROUP_VALUES, form=True)
        self.assertEqual(chat.status_code, 403, chat.text)
        self.assertEqual(chat.json().get("action"), "model_catalog.write")
        self.assertEqual(self.run_admin_calls, [], "无权限不得生成计划")
        self.assertEqual(main._plans, {}, "无权限不得签发或保存计划")

        # 有权限账号出计划后，换无权限账号执行 apply 同样被拒且不落库。
        self.ctx = self._ctx(self.root_id, "root", "Root")
        plan = await self.plan(VALID_GROUP_OP, form=False)
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        issued = await self.reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        calls_before = len(self.run_admin_calls)
        self.ctx = self.reader_ctx
        denied = await self.apply(token, proof)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json().get("action"), "model_catalog.write")
        self.assertEqual(len(self.run_admin_calls), calls_before, "无权限 apply 不得执行落库")
        self.assertIn(token, main._plans, "被拒的计划不得被消耗")
        self.record_reload.assert_not_awaited()

    # ── AC-3 ────────────────────────────────────────────────────────────────

    def _chat_values(self, op: dict) -> dict:
        values = {}
        for key, value in op.items():
            if key == "op":
                continue
            if key == "published":
                values[key] = "true" if value else "false"
            elif key == "visible_orgs":
                values[key] = ",".join(value) if isinstance(value, list) else value
            elif value is None:
                values[key] = ""
            else:
                values[key] = str(value)
        return values

    async def test_ac3_illegal_model_group_fields_rejected_on_both_lines_without_plan_or_write(self):
        before = self.db_snapshot()
        cases = [
            (
                "empty_name",
                {**VALID_GROUP_BASE_OP, "id": ""},
                "form_validation_failed",
                "id",
                "必填",
            ),
            (
                "bad_name_format",
                {**VALID_GROUP_BASE_OP, "id": "Bad Group"},
                "form_validation_failed",
                "id",
                "非法",
            ),
            (
                "negative_context",
                {**VALID_GROUP_BASE_OP, "default_context_window": -1},
                "form_validation_failed",
                "default_context_window",
                "负数",
            ),
            (
                "non_int_output",
                {**VALID_GROUP_BASE_OP, "default_max_output_tokens": "abc"},
                "form_validation_failed",
                "default_max_output_tokens",
                "整数",
            ),
            (
                "bad_org_format",
                {**VALID_GROUP_BASE_OP, "visibility_mode": "selected", "visible_orgs": ["Bad Org"]},
                "form_validation_failed",
                "visible_orgs",
                "非法",
            ),
            (
                "selected_without_orgs",
                {**VALID_GROUP_BASE_OP, "visibility_mode": "selected", "visible_orgs": []},
                "form_validation_failed",
                "visible_orgs",
                "至少",
            ),
            (
                "bad_visibility_mode",
                {**VALID_GROUP_BASE_OP, "visibility_mode": "nobody"},
                "form_validation_failed",
                "visibility_mode",
                "只能是",
            ),
            (
                "bad_sort_strategy",
                {**VALID_GROUP_BASE_OP, "sort_strategy": "random"},
                "form_validation_failed",
                "sort_strategy",
                "只能是",
            ),
            (
                "description_control_char",
                {**VALID_GROUP_BASE_OP, "description": "说明\u0007"},
                "form_validation_failed",
                "description",
                "控制字符",
            ),
            (
                "missing_org",
                {**VALID_GROUP_BASE_OP, "visibility_mode": "selected", "visible_orgs": ["nope"]},
                "change_document_rejected",
                None,
                "可见组织不存在：nope",
            ),
            (
                "disabled_org",
                {**VALID_GROUP_BASE_OP, "visibility_mode": "selected", "visible_orgs": ["org-off"]},
                "change_document_rejected",
                None,
                "可见组织已停用：org-off",
            ),
            (
                "missing_model_group",
                {**VALID_GROUP_BASE_OP, "id": "missing-group"},
                "change_document_rejected",
                None,
                "模型组在登记里不存在：missing-group",
            ),
        ]
        for label, op, expected_error, expected_field, fragment in cases:
            with self.subTest(case=label):
                values = self._chat_values(op)
                for line in ("page", "chat"):
                    response = await self.plan(
                        op,
                        values=values if line == "chat" else None,
                        form=(line == "chat"),
                        reason="非法模型组样本",
                    )
                    self.assertEqual(response.status_code, 422, f"{label}/{line}: {response.text}")
                    body = response.json()
                    self.assertEqual(body.get("error"), expected_error, f"{label}/{line}: {body}")
                    if expected_error == "form_validation_failed":
                        self.assertIn(fragment, str(body.get("detail") or ""), f"{label}/{line}: {body}")
                        errors = body.get("errors") or []
                        self.assertTrue(errors, f"{label}/{line}: {body}")
                        matching = [item for item in errors if item.get("field") == expected_field]
                        self.assertTrue(matching, f"{label}/{line} 应指出字段 {expected_field}: {errors}")
                        self.assertTrue(
                            any(fragment in str(item.get("message") or "") for item in matching),
                            f"{label}/{line} 原因应含 {fragment}: {matching}",
                        )
                    else:
                        self.assertIn(fragment, str(body.get("detail") or ""), f"{label}/{line}: {body}")
                    self.assertIsNone(body.get("change_token"), f"{label}/{line} 不得签发 token")
                self.assertEqual(main._plans, {}, f"{label} 不得写计划表")
                self.assertEqual(self.run_admin_calls, [], f"{label} 不得调用计划/落库")
                self.record_reload.assert_not_awaited()
        self.assertEqual(self.db_snapshot(), before, "非法样本不得落库")

        # 绕过确认直接 apply：空或伪造 token 一律 422，不落库。
        for payload in ({"change_token": ""}, {"change_token": "forged-token"}, {}):
            with self.subTest(apply_payload=payload):
                forged = await self.client.post("/api/change/apply", json=payload)
                self.assertEqual(forged.status_code, 422, forged.text)
                self.assertEqual(forged.json()["error"], "change_token_invalid")
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(self.db_snapshot(), before)

        # 修正后合法模型组变更可正常确认（出 token、影响面可用、标记二次验证）。
        self.plan_changes = [group_change()]
        fixed = await self.plan(VALID_GROUP_OP, values=VALID_GROUP_VALUES, form=True, reason="修正后合法")
        self.assertEqual(fixed.status_code, 200, fixed.text)
        fixed_body = fixed.json()
        self.assertTrue(fixed_body["impact"]["available"])
        self.assertTrue(fixed_body["reauth"]["required"])
        self.assertTrue(fixed_body["change_token"])
        self.assertIn(fixed_body["change_token"], main._plans)

    async def test_ac3_model_group_impact_available_and_public_unavailable_gate_blocks_other_ops(self):
        self.plan_changes = [group_change()]
        with mock.patch.object(main, "USAGE_DB", ""):
            # 模型组变更不接用量库也直接可用并签发 token（不触发「影响面不可用」阻塞）。
            model_group = await self.plan(VALID_GROUP_OP, form=False, reason="模型组变更")
            self.assertEqual(model_group.status_code, 200, model_group.text)
            mg_body = model_group.json()
            self.assertTrue(mg_body["impact"]["available"], mg_body["impact"])
            self.assertIsNone(mg_body["impact"]["reason"])
            self.assertEqual(mg_body["impact"]["model_groups"], [])
            self.assertEqual(mg_body["impact"]["organizations"], [])
            self.assertEqual(mg_body["impact"]["keys"], 0)
            self.assertTrue(mg_body["change_token"], "模型组变更影响面可用，三项齐备应签发 token")
            self.assertIn(mg_body["change_token"], main._plans)
            main._plans.clear()

            # 公共影响面门禁：用接入点操作验证（未接用量库 → 影响面算不出来 → 不能确认）。
            endpoint_op = {
                "op": "endpoint.upsert",
                "id": "e1",
                "provider_id": "deepseek",
                "model_name": "m-alpha",
                "native_format": "openai_chat",
                "upstream_model": "m-alpha",
                "base_url": "https://api.example.com",
                "model_kind": "chat",
                "priority": 100,
                "enabled": True,
            }
            endpoint_change = {
                "op": "endpoint.upsert",
                "id": "e1",
                "before": {"model_name": "m-alpha", "priority": 10},
                "after": {"model_name": "m-alpha", "priority": 100},
            }
            self.plan_changes = [endpoint_change]
            calls_before = len(self.run_admin_calls)
            blocked = await self.client.post(
                "/api/change/plan", json={"ops": [endpoint_op], "reason": "公共影响面门禁"}
            )
            self.assertEqual(blocked.status_code, 200, blocked.text)
            blocked_body = blocked.json()
            self.assertTrue(blocked_body["report"]["ok"])
            self.assertFalse(blocked_body["impact"]["available"])
            self.assertEqual(blocked_body["impact"]["reason"], "usage_db_not_configured")
            self.assertIsNone(blocked_body["change_token"], "影响面不可用时不得签发 change_token")
            self.assertEqual(main._plans, {})

            for payload in ({"change_token": ""}, {"change_token": "nope"}):
                rejected = await self.client.post("/api/change/apply", json=payload)
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(rejected.json()["error"], "change_token_invalid")
            self.assertEqual(
                len(self.run_admin_calls), calls_before + 1, "被拒 apply 不得执行落库，只跑了预览"
            )
            self.record_reload.assert_not_awaited()

        # 补齐用量库后同一接入点变更影响面可用、可签发并应用（#243 三项门禁与重载结果回归）。
        self.apply_changes = [endpoint_change]
        ready = await self.client.post(
            "/api/change/plan", json={"ops": [endpoint_op], "reason": "补齐后模型类变更"}
        )
        self.assertEqual(ready.status_code, 200, ready.text)
        ready_body = ready.json()
        self.assertTrue(ready_body["impact"]["available"], ready_body["impact"])
        token = ready_body["change_token"]
        self.assertTrue(token, "补齐影响面后应签发 change_token")
        applied = await self.apply(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["reload"], self.reload_result)
        self.record_reload.assert_awaited_once()
        self.assertEqual(self.record_reload.await_args.args[2], result["change_id"])


    # ── D1 回归：真实 /api/change/plan confirm.model_groups 投影（2027-01-01） ──────

    async def test_d1_confirm_model_groups_attr_only_is_fit_note_without_generic_empty_text(self):
        before = {"published": True, "visibility_mode": "all", "visible_orgs": [], "display_name": "Alpha"}
        after = dict(before, display_name="Alpha 新名", sort_order=20)
        self.plan_changes = [group_change(before, after)]
        response = await self.plan(VALID_GROUP_OP, form=False, reason="只改属性")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["report"]["ok"])
        line = body["confirm"]["model_groups"]
        self.assertEqual(line, "模型组属性 / 发布可见性变更，不直接改变客户端模型路由", line)
        self.assertNotIn("没有匹配的模型组", line)
        self.assertNotIn("不涉及客户端模型", line)
        self.assertNotIn("（", line, "仅属性变更不产生发布/可见前后行")
        self.assertTrue(body["change_token"], "D1 修复后三项齐备应签发 change_token")

    async def test_d1_confirm_model_groups_publish_visibility_changes_before_after(self):
        before = {"published": True, "visibility_mode": "all", "visible_orgs": []}
        after = {"published": False, "visibility_mode": "selected", "visible_orgs": ["org-a"]}
        self.plan_changes = [group_change(before, after)]
        response = await self.plan(VALID_GROUP_OP, form=False, reason="发布与可见性变更")
        self.assertEqual(response.status_code, 200, response.text)
        line = response.json()["confirm"]["model_groups"]
        self.assertEqual(
            line,
            "模型组属性 / 发布可见性变更，不直接改变客户端模型路由"
            "（对外发布：已发布 → 未发布；可见性：所有组织可见 → 仅选定组织可见；可见组织：无 → org-a）",
            line,
        )
        self.assertNotIn("没有匹配的模型组", line)

    async def test_d1_confirm_model_groups_new_group_before_null_uses_none_to_current(self):
        after = {"published": True, "visibility_mode": "selected", "visible_orgs": ["org-a"]}
        self.plan_changes = [group_change(None, after)]
        response = await self.plan(VALID_GROUP_OP, form=False, reason="新建模型组")
        self.assertEqual(response.status_code, 200, response.text)
        line = response.json()["confirm"]["model_groups"]
        self.assertEqual(
            line,
            "模型组属性 / 发布可见性变更，不直接改变客户端模型路由"
            "（对外发布：无 → 已发布；可见性：无 → 仅选定组织可见；可见组织：无 → org-a）",
            "新建 before=null 按「无 → 当前值」展示，不伪造改前值",
        )

    async def test_d1_confirm_model_groups_other_ops_unchanged(self):
        from server.system import write_confirm as wc

        self.assertEqual(wc._describe_plan_model_groups([{"op": "setting.upsert"}], {}), "不涉及（这份变更改的是统计设置）")
        self.assertNotIn("模型组属性", wc._describe_plan_model_groups([{"op": "setting.upsert"}], {}))
        provider = {"op": "provider.upsert", "id": "deepseek", "before": {}, "after": {}}
        self.assertEqual(
            wc._describe_plan_model_groups([provider], {"model_groups": ["deepseek-flash"], "organizations": []}),
            "deepseek-flash",
            "非模型组操作沿用原影响面投影，显示受影响模型组列表",
        )
