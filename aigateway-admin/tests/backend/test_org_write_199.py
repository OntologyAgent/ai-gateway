"""议题 #199 新建与改名组织：管理面路由、对话预填/表单与权限边界单测。

覆盖：
- AC-1 / AC-2：页面与对话共用 org.upsert / org.disable 预览确认，取消零变化，身份库改动不触发重载；
  同编号同类型按修改走同一 op，租户由管理面注入内置租户、不允许界面改写；类型不可变预览拒绝不出令牌。
- AC-3：对话 org_upsert 隐藏带回联系人（不 trim、不校验、空值不伪造）、缺列老库不传、模型上限不传；
  对话表单只保留核心字段；页面改联系人后对话预填取最新值，页面与对话读结果核心字段一致。
- AC-4：非法编号 / 超长展示名 / 未知类型预览拒绝零写库；缺展示名列老库带展示名预览拒绝无令牌、
  不带展示名照常成功；无 identity.write 角色计划与应用均 403 且零变化，对话写工具动作同一权限。

夹具全部用临时 SQLite 与明显测试哨兵，不读 .local/ 或 keys/；断言不写死全局计数。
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
from server.auth.store import AuthStore
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.prefills import config_prefills as cp

# 明显测试哨兵：联系人不是凭据，但测试也不把任何口令/令牌写进夹具或断言。
CONTACT_NAME = "张三（测试联系人）"
CONTACT_EMAIL = "owner-199@example.com"
UPDATED_CONTACT_NAME = "李四（测试联系人）"
UPDATED_CONTACT_EMAIL = "lisi-199@example.com"
LEGACY_BAD_EMAIL = "legacy@@bad"

# #544 C-6：组织目录入口改用完整 missing_identity_model 检查（7 表 + virtual_keys 归属列），
# 原先只建 2 张身份表的精简夹具补全到与当前结构一致的必需表/列，保留本文件目录 200 的验证语义；
# OLD_ORGS_DDL 仍用于「缺联系人列旧库」预填用例（不经过组织目录入口），故意保持缺列。
FULL_ORGS_DDL = (
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, "
    "enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT);"
    "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, "
    "display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL);"
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, "
    "user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, "
    "PRIMARY KEY (user_id, organization_id));"
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, "
    "name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1);"
    "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', "
    "enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id));"
    "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, "
    "name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1);"
    "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, "
    "kill_switch INTEGER NOT NULL DEFAULT 0);"
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, "
    "enabled INTEGER NOT NULL, organization_id TEXT, team_id TEXT, user_id TEXT, project_id TEXT, agent_id TEXT, "
    "is_service_account INTEGER NOT NULL DEFAULT 0);"
)

OLD_ORGS_DDL = (
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, "
    "enabled INTEGER NOT NULL, name TEXT, cost_center TEXT);"
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, "
    "user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, "
    "PRIMARY KEY (user_id, organization_id));"
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, "
    "name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1);"
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, "
    "enabled INTEGER NOT NULL, organization_id TEXT, team_id TEXT);"
)

NO_IDENTITY_WRITE_ROLES = (
    "ops",
    "cost_admin",
    "internal_readonly",
    "internal_member",
    "org_admin",
    "org_member",
)


class OrgWriteRoutes199Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        for path, sql in (
            (self.registry, "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"),
            (self.usage, "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"),
        ):
            conn = sqlite3.connect(path)
            conn.executescript(sql)
            conn.commit()
            conn.close()
        self.ctx = {
            "account_id": "acc-199",
            "login_name": "root199",
            "display_name": "Root 199",
            "kind": "internal",
            "session_id": "sess-199",
        }
        self.role = "platform_admin"
        self.admin_calls: list[dict] = []
        self.plan_result: tuple | None = None
        self.apply_result: tuple | None = None
        self.impact = {"available": True, "model_groups": [], "organizations": []}

        async def fake_run_admin(doc, plan_only):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
            if plan_only and self.plan_result is not None:
                return self.plan_result
            if not plan_only and self.apply_result is not None:
                return self.apply_result
            changes = [
                {"op": str(op.get("op")), "id": str(op.get("id") or "")}
                for op in doc.get("ops") or []
                if isinstance(op, dict)
            ]
            report = {"ok": True, "changes": changes, "reload_required": False, "errors": []}
            return (0, report, None, None)

        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None}
        )
        self.record_reload = mock.AsyncMock()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_estimate_impact", side_effect=lambda report: self.impact),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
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

    # ── 夹具 ───────────────────────────────────────────────────────────────

    def _create_keys_db(self, *, full: bool = True, rows: list[tuple] | None = None) -> None:
        if self.keys.exists():
            self.keys.unlink()
        conn = sqlite3.connect(self.keys)
        conn.executescript(FULL_ORGS_DDL if full else OLD_ORGS_DDL)
        if full:
            for row in rows or []:
                conn.execute(
                    "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, "
                    "contact_name, contact_email, models) VALUES (?,?,?,?,?,?,?,?,?)",
                    row,
                )
        else:
            for row in rows or []:
                conn.execute(
                    "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center) "
                    "VALUES (?,?,?,?,?,?)",
                    row,
                )
        conn.commit()
        conn.close()

    def _org_row(self, org_id: str) -> dict | None:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    # ── AC-1 / AC-2 ────────────────────────────────────────────────────────

    async def test_ac1_page_org_plan_apply_keeps_ops_cancel_zero_change_and_no_reload(self):
        self._create_keys_db(
            full=True,
            rows=[("org-fin", "t1", "internal", 1, "财务部", "CC-1001", CONTACT_NAME, CONTACT_EMAIL, "[]")],
        )
        created = {
            "op": "org.upsert",
            "id": "org-new",
            "kind": "internal",
            "enabled": True,
            "name": "新财务部",
            "cost_center": "CC-2002",
            "contact_name": CONTACT_NAME,
            "contact_email": CONTACT_EMAIL,
        }
        plan = await self.client.post("/api/change/plan", json={"ops": [created], "reason": "新建组织"})
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        self.assertFalse(body["report"]["reload_required"])
        token = body.get("change_token")
        self.assertTrue(token, "预览通过应签发一次性确认令牌")
        self.assertEqual(len(self.admin_calls), 1)
        self.assertTrue(self.admin_calls[0]["plan_only"])
        sent = self.admin_calls[0]["doc"]["ops"][0]
        self.assertEqual(sent["tenant_id"], "t1", "租户由管理面注入内置租户")
        self.assertEqual(sent["contact_name"], CONTACT_NAME)
        self.assertEqual(sent["contact_email"], CONTACT_EMAIL)
        self.assertNotIn("models", sent, "对话/页面不传模型上限，由网关保留原值")
        # 取消预览：不调用应用、不重载、不写库
        self.assertEqual(len(self.admin_calls), 1, "取消预览不得调用网关应用")
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertIsNone(self._org_row("org-new"), "只预览不落库")
        main._plans.pop(token, None)

        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        # 令牌已被丢弃，应用须失败，证明取消后不会误落库
        self.assertEqual(applied.status_code, 422)
        self.assertEqual(len(self.admin_calls), 1)

        # 正式预览并应用新建
        plan2 = await self.client.post("/api/change/plan", json={"ops": [created], "reason": "新建组织"})
        token2 = plan2.json()["change_token"]
        applied2 = await self.client.post("/api/change/apply", json={"change_token": token2})
        self.assertEqual(applied2.status_code, 200, applied2.text)
        applied_body = applied2.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertFalse(applied_body["reload"]["called"], "身份库写操作不触发网关重载")
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertEqual([call["plan_only"] for call in self.admin_calls], [True, True, False])

        # 同编号同类型再次提交走同一 org.upsert（按修改处理，不换 op、不新增旁路）
        modified = {**created, "name": "新财务部·已改名"}
        plan3 = await self.client.post("/api/change/plan", json={"ops": [modified], "reason": "改名"})
        self.assertEqual(plan3.status_code, 200, plan3.text)
        third = self.admin_calls[-1]["doc"]["ops"][0]
        self.assertEqual((third["op"], third["id"], third["kind"]), ("org.upsert", "org-new", "internal"))
        self.assertEqual(third["name"], "新财务部·已改名")
        self.assertEqual(third["contact_name"], CONTACT_NAME)
        self.assertEqual(self.gateway_reload.await_count, 0)
        # 审计/变更记录里不出现凭据类字段
        raw = json.dumps(self.admin_calls, ensure_ascii=False)
        for forbidden in ("password", "key_hash", "reauth_token", "secret"):
            self.assertNotIn(forbidden, raw)

    async def test_ac2_org_type_change_preview_rejected_no_token_and_tenant_injected(self):
        self._create_keys_db(
            full=True,
            rows=[("org-x", "t1", "internal", 1, "原组织", "CC-1", CONTACT_NAME, CONTACT_EMAIL, None)],
        )
        self.plan_result = (
            2,
            {
                "ok": False,
                "mode": "plan",
                "exit_code": 2,
                "errors": ["组织类型建好后不可修改（org-x 现在是 internal，不能改成 external）"],
                "changes": [
                    {
                        "op": "org.upsert",
                        "id": "org-x",
                        "before": {"kind": "internal"},
                        "after": {"kind": "external"},
                    }
                ],
                "reload_required": False,
            },
            None,
            None,
        )
        rejected = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "org.upsert", "id": "org-x", "kind": "external", "enabled": True, "name": "改名"}]},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        body = rejected.json()
        self.assertFalse(body["report"]["ok"])
        self.assertTrue(any("组织类型建好后不可修改" in err for err in body["report"]["errors"]))
        self.assertIsNone(body.get("change_token"), "预览被拒不得签发变更令牌")
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.admin_calls), 1)
        self.assertTrue(self.admin_calls[0]["plan_only"])
        self.assertEqual(self._org_row("org-x")["kind"], "internal", "被拒零变化")

        bogus = await self.client.post("/api/change/apply", json={"change_token": "not-a-token-199"})
        self.assertEqual(bogus.status_code, 422)
        self.assertEqual(len(self.admin_calls), 1)

        # 界面/接口传入 tenant_id 也会被内置租户覆盖：所属租户不能经管理面改写
        self.plan_result = None
        injected = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [
                    {
                        "op": "org.upsert",
                        "id": "org-x",
                        "tenant_id": "t-evil",
                        "kind": "internal",
                        "enabled": True,
                        "name": "原组织",
                        "contact_name": CONTACT_NAME,
                        "contact_email": CONTACT_EMAIL,
                    }
                ]
            },
        )
        self.assertEqual(injected.status_code, 200, injected.text)
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"][0]["tenant_id"], "t1")
        self.assertTrue(injected.json().get("change_token"))

    async def test_ac2_org_disable_plan_apply_and_no_reload(self):
        self._create_keys_db(
            full=True,
            rows=[("org-x", "t1", "internal", 1, "原组织", "CC-1", CONTACT_NAME, CONTACT_EMAIL, "[]")],
        )
        plan = await self.client.post(
            "/api/change/plan", json={"ops": [{"op": "org.disable", "id": "org-x"}], "reason": "停用组织"}
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"][0], {"op": "org.disable", "id": "org-x"})
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertFalse(applied.json()["reload"]["called"])
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

    # ── AC-3 ───────────────────────────────────────────────────────────────

    async def test_ac3_chat_org_prefill_returns_contacts_and_form_stays_core_only(self):
        self._create_keys_db(
            full=True,
            rows=[
                ("org-a", "t1", "internal", 1, "研发部", "CC-01", CONTACT_NAME, CONTACT_EMAIL, '["m-alpha"]'),
                ("org-empty", "t1", "external", 0, "空联系人", "", None, "", None),
            ],
        )
        proposed = chat_write.propose("org_upsert", {"id": "org-a"})
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(proposed["prefill"].get("contact_name"), CONTACT_NAME)
        self.assertEqual(proposed["prefill"].get("contact_email"), CONTACT_EMAIL)
        self.assertEqual(
            proposed["defaults"],
            {"contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models_supported": "1"},
            "已有组织预填应把联系人放进隐藏默认值，并按 #140 带出 models_supported 与模型上限",
        )
        self.assertEqual(proposed["prefill"].get("models"), "m-alpha", "#140 对话组织表单预填模型上限")
        fields = [field["name"] for field in proposed["form"]["fields"]]
        self.assertEqual(len(fields), 6)
        for name in ("id", "kind", "enabled", "name", "cost_center", "models"):
            self.assertIn(name, fields)
        for forbidden in ("contact_name", "contact_email"):
            self.assertNotIn(forbidden, fields, "联系人仍不在对话表单显示，只隐藏带回")
        description = chat_write.WRITE_KINDS["org_upsert"].get("description", "")
        for needle in ("联系人", "模型上限", "保留原值"):
            self.assertIn(needle, description, "表单说明要写清联系人、模型上限保留原值")

        # 新建组织：不伪造联系人默认值；models_supported 按列探测仍带出
        created = chat_write.propose("org_upsert", {"id": "org-new"})
        self.assertTrue(created.get("ok"), created)
        self.assertEqual(created["defaults"], {"models_supported": "1"})
        self.assertEqual([f["name"] for f in created["form"]["fields"]], fields)

        # null / 空串联系人：不伪造联系人默认值，避免把空值当改动写回
        empty = chat_write.propose("org_upsert", {"id": "org-empty"})
        self.assertTrue(empty.get("ok"), empty)
        self.assertEqual(empty["defaults"], {"models_supported": "1"})

        # 停用表单不把联系人带进表单或默认值
        disable = chat_write.propose("org_disable", {"id": "org-a"})
        self.assertTrue(disable.get("ok"), disable)
        self.assertEqual(disable["defaults"], {})
        self.assertEqual([f["name"] for f in disable["form"]["fields"]], ["id", "enabled"])

    async def test_ac3_chat_org_prefill_old_db_missing_contact_columns_no_fabrication(self):
        self._create_keys_db(full=False, rows=[("org-a", "t1", "internal", 1, "研发部", "CC-01")])
        proposed = chat_write.propose("org_upsert", {"id": "org-a"})
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(proposed["defaults"], {"models_supported": "0"}, "缺列老库不传联系人也并不伪造，models_supported=0")
        old_fields = [field["name"] for field in proposed["form"]["fields"]]
        self.assertEqual(len(old_fields), 6)
        for name in ("id", "kind", "enabled", "name", "cost_center", "models"):
            self.assertIn(name, old_fields)
        self.assertEqual(proposed["prefill"]["name"], "研发部")
        self.assertEqual(proposed["prefill"]["cost_center"], "CC-01")
        disable = chat_write.propose("org_disable", {"id": "org-a"})
        self.assertTrue(disable.get("ok"), disable)
        self.assertEqual(disable["defaults"], {})

    async def test_ac3_page_and_chat_org_queries_consistent_after_page_update(self):
        self._create_keys_db(
            full=True,
            rows=[("org-a", "t1", "internal", 1, "研发部", "CC-01", CONTACT_NAME, CONTACT_EMAIL, '["m-alpha"]')],
        )
        page = await self.client.get("/api/organizations")
        self.assertEqual(page.status_code, 200, page.text)
        page_row = {row["id"]: row for row in page.json()["organizations"]}["org-a"]
        self.assertEqual(page_row["contact_name"], CONTACT_NAME)
        self.assertEqual(page_row["contact_email"], CONTACT_EMAIL)
        self.assertEqual(page_row["name"], "研发部")

        listed = chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)
        self.assertTrue(listed.get("ok"), listed)
        chat_row = {row["id"]: row for row in listed["organizations"]}["org-a"]
        for key in ("id", "kind", "enabled", "name", "cost_center"):
            self.assertEqual(chat_row.get(key), page_row.get(key), key)
        self.assertNotIn("contact_name", chat_row, "对话查询仍只返回核心字段，不新增联系人输出")

        # 页面改联系人后，两线读结果与对话预填都取最新值
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE organizations SET name = ?, cost_center = ?, contact_name = ?, contact_email = ? WHERE id = ?",
            ("研发二部", "CC-02", UPDATED_CONTACT_NAME, UPDATED_CONTACT_EMAIL, "org-a"),
        )
        conn.commit()
        conn.close()
        page_after = {
            row["id"]: row for row in (await self.client.get("/api/organizations")).json()["organizations"]
        }["org-a"]
        chat_after = {
            row["id"]: row for row in chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)["organizations"]
        }["org-a"]
        for key in ("id", "kind", "enabled", "name", "cost_center"):
            self.assertEqual(chat_after.get(key), page_after.get(key), key)
        self.assertEqual(page_after["name"], "研发二部")
        proposed = chat_write.propose("org_upsert", {"id": "org-a"})
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(
            proposed["defaults"],
            {"contact_name": UPDATED_CONTACT_NAME, "contact_email": UPDATED_CONTACT_EMAIL, "models_supported": "1"},
            "页面改联系人后，对话再改名必须带回最新联系人",
        )
        self.assertEqual(proposed["prefill"].get("models"), "m-alpha")

    # ── AC-4 ───────────────────────────────────────────────────────────────

    async def test_ac4_invalid_org_inputs_rejected_at_preview_without_token_or_write(self):
        self._create_keys_db(
            full=True,
            rows=[("org-a", "t1", "internal", 1, "研发部", "CC-01", CONTACT_NAME, CONTACT_EMAIL, "[]")],
        )
        before = self._org_row("org-a")
        cases = [
            ({"id": "Bad ID", "kind": "internal", "name": "财务部"}, "id"),
            ({"id": "org-long", "kind": "internal", "name": "长" * 65}, "name"),
            ({"id": "org-kind", "kind": "partner", "name": "财务部"}, "kind"),
        ]
        for values, field in cases:
            with self.subTest(field=field, values=values):
                response = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [{"op": "org.upsert", "enabled": True, **values}]},
                )
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "form_validation_failed")
                fields = {item.get("field") for item in body.get("errors", [])}
                self.assertIn(field, fields, body)
        self.assertEqual(self.admin_calls, [], "非法输入不得进入网关预览")
        self.assertEqual(main._plans, {}, "非法输入不得签发令牌")
        self.assertEqual(self._org_row("org-a"), before, "非法输入零变化")
        self.assertIsNone(self._org_row("org-long"))
        self.assertIsNone(self._org_row("org-kind"))
        denied_apply = await self.client.post("/api/change/apply", json={"change_token": "bad-199"})
        self.assertEqual(denied_apply.status_code, 422)

    async def test_ac4_old_db_missing_name_rejected_without_token_and_plain_create_accepted(self):
        old_db_error = (
            "身份库的展示用列不全（这组要有：organizations.name），存不了组织展示名。"
            "先运行 admin migrate --keys <path> 升级身份库补上这一列（或给 organizations 表补上这一列）再来；"
            "其它字段照常可改。"
        )
        self.plan_result = (
            2,
            {
                "ok": False,
                "mode": "plan",
                "exit_code": 2,
                "errors": [old_db_error],
                "changes": [
                    {"op": "org.upsert", "id": "org-new", "before": None, "after": {"id": "org-new", "name": "带名"}}
                ],
                "reload_required": False,
            },
            None,
            None,
        )
        rejected = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [
                    {
                        "op": "org.upsert",
                        "id": "org-new",
                        "kind": "internal",
                        "enabled": True,
                        "name": "带展示名新建",
                        "contact_name": CONTACT_NAME,
                        "contact_email": CONTACT_EMAIL,
                    }
                ]
            },
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        body = rejected.json()
        self.assertFalse(body["report"]["ok"])
        self.assertEqual(body["report"]["exit_code"], 2)
        self.assertIsNone(body.get("change_token"), "老库缺展示名被拒不得签发令牌")
        self.assertEqual(main._plans, {})
        hint = json.dumps(body, ensure_ascii=False)
        self.assertIn("admin migrate --keys", hint)
        self.assertIn("升级", hint)
        self.assertEqual(len(self.admin_calls), 1)
        self.assertTrue(self.admin_calls[0]["plan_only"])
        bogus = await self.client.post("/api/change/apply", json={"change_token": "bad-199"})
        self.assertEqual(bogus.status_code, 422)
        self.assertEqual(len(self.admin_calls), 1)

        # 同一老库不带展示名新建：照常成功并进入应用
        self.plan_result = None
        plain = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [
                    {
                        "op": "org.upsert",
                        "id": "org-plain",
                        "kind": "internal",
                        "enabled": True,
                        "contact_name": CONTACT_NAME,
                        "contact_email": CONTACT_EMAIL,
                    }
                ]
            },
        )
        self.assertEqual(plain.status_code, 200, plain.text)
        token = plain.json().get("change_token")
        self.assertTrue(token)
        self.assertNotIn("name", self.admin_calls[-1]["doc"]["ops"][0])
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertFalse(applied.json()["reload"]["called"])

    async def test_ac4_no_identity_write_role_denied_plan_apply_and_chat_tool(self):
        self._create_keys_db(
            full=True,
            rows=[("org-a", "t1", "internal", 1, "研发部", "CC-01", CONTACT_NAME, CONTACT_EMAIL, "[]")],
        )
        before = self._org_row("org-a")
        seeded = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [
                    {
                        "op": "org.upsert",
                        "id": "org-a",
                        "kind": "internal",
                        "enabled": True,
                        "name": "改名",
                        "contact_name": CONTACT_NAME,
                        "contact_email": CONTACT_EMAIL,
                    }
                ]
            },
        )
        self.assertEqual(seeded.status_code, 200, seeded.text)
        token = seeded.json().get("change_token")
        self.assertTrue(token)
        self.assertEqual(len(self.admin_calls), 1)

        for role in NO_IDENTITY_WRITE_ROLES:
            with self.subTest(role=role):
                self.role = role
                for op in (
                    {"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "name": "越权改名"},
                    {"op": "org.disable", "id": "org-a"},
                ):
                    denied = await self.client.post("/api/change/plan", json={"ops": [op]})
                    self.assertEqual(denied.status_code, 403, denied.text)
                    payload = denied.json()
                    self.assertEqual(payload.get("error"), "forbidden")
                    self.assertEqual(payload.get("action"), "identity.write")
                applied = await self.client.post("/api/change/apply", json={"change_token": token})
                self.assertEqual(applied.status_code, 403, applied.text)
                self.assertEqual(applied.json().get("action"), "identity.write")
                self.assertEqual(len(self.admin_calls), 1, "无权限请求不得进入网关")
                self.assertIn(token, main._plans, "被拒的应用不得消费令牌")
                self.assertFalse(main._plans[token]["used"])
                self.assertEqual(self._org_row("org-a"), before, "无权限请求零变化")
                for tool in ("propose_org_upsert", "propose_org_disable"):
                    self.assertEqual(perm.tool_action(tool), "identity.write")
                    self.assertFalse(perm.evaluate(role, perm.tool_action(tool)).allowed, (role, tool))
                self.assertFalse(perm.evaluate(role, "identity.write").allowed)

        # 有权限账号仍可用同一令牌正常应用，证明被拒请求没有改动任何状态
        self.role = "platform_admin"
        final = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(final.status_code, 200, final.text)
        self.assertEqual(len(self.admin_calls), 2)
        self.assertFalse(final.json()["reload"]["called"])
        # 写工具动作与页面写表单同一权限动作
        self.assertEqual(perm.WRITE_KIND_ACTIONS["org_upsert"], "identity.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["org_disable"], "identity.write")


class OrgPrefillLegacyContact199Tests(unittest.TestCase):
    """不经过路由的预填边界：存量非法格式联系人原样带回，不在预填层改写或校验。"""

    def test_prefill_org_contact_values_are_returned_verbatim_for_legacy_data(self):
        with TemporaryDirectory() as tmp:
            keys = Path(tmp) / "keys.db"
            conn = sqlite3.connect(keys)
            conn.executescript(FULL_ORGS_DDL)
            conn.execute(
                "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, "
                "contact_name, contact_email, models) VALUES (?,?,?,?,?,?,?,?,?)",
                ("org-legacy", "t1", "external", 1, "老组织", "CC-9", " 保留空格 ", LEGACY_BAD_EMAIL, "[]"),
            )
            conn.commit()
            conn.close()
            with mock.patch.object(main, "KEYS_DB", str(keys)):
                values, err = cp.prefill_org_upsert({"id": "org-legacy"})
                self.assertIsNone(err)
                self.assertEqual(values["contact_name"], " 保留空格 ")
                self.assertEqual(values["contact_email"], LEGACY_BAD_EMAIL)
                proposed = chat_write.propose("org_upsert", {"id": "org-legacy"})
                self.assertTrue(proposed.get("ok"), proposed)
                self.assertEqual(proposed["defaults"]["contact_name"], " 保留空格 ")
                self.assertEqual(proposed["defaults"]["contact_email"], LEGACY_BAD_EMAIL)
                self.assertEqual(proposed["defaults"].get("models_supported"), "1")


if __name__ == "__main__":
    unittest.main()
