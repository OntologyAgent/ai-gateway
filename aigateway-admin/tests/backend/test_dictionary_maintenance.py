"""#90 应用 / 工具归属字典维护：测试方案 docs/test/90-应用工具归属字典.md。

覆盖 AC-1 至 AC-4：
- AC-4：GET /api/dictionary 对绑定范围角色（组织管理员、组织成员、内部成员，含有/无团队与无绑定）统一返回空集；
  内部四角色可读全部条目与默认密钥引用数；写操作无权限被拒且零变化；缺身份库配置/缺字典表 503；对话对绑定角色无入口；
- AC-1：条目启用状态、默认密钥引用数按 virtual_keys 默认列实时统计（含停用/吊销未删行）、默认 0、变化可见、
  新建/改名/停用/启用走 /api/change/plan 同一动作与内置租户注入；
- AC-2：对话读工具 list_dictionary 与读接口结果一致、按类型过滤、引用数一致；写表单预填/字段校验与只读角色裁剪一致；
- AC-3：非法类型/编号/超长名称在接口、对话预填与表单被拒；老库读 503 与迁移提示、对话读工具与写预填提示迁移命令；
  页面/对话/变更说明/README 文案只呈现应用 / 工具，不再把项目当作字典类型。

测试用夹具全部是临时 SQLite 与明显测试哨兵，不读 .local/ 或 keys/，不含真实密钥。
"""

from __future__ import annotations

import json
import re
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write

ADMIN_ROOT = Path(__file__).resolve().parents[2]

INTERNAL_ACCOUNTS = (
    ("platform_admin", "acc-platform"),
    ("ops", "acc-ops"),
    ("cost_admin", "acc-cost"),
    ("internal_readonly", "acc-readonly"),
)

BOUND_ACCOUNTS = (
    ("org_admin（无团队）", "acc-orgadmin"),
    ("org_member（无团队）", "acc-orgmember"),
    ("org_member（团队项目范围）", "acc-orgmember-team"),
    ("internal_member（无团队）", "acc-internalmember"),
    ("internal_member（团队项目范围）", "acc-internalmember-team"),
)

# 无有效成员关系的绑定角色与未知角色保持默认拒绝（403），不改既有授权结果。
DENIED_READ_ACCOUNTS = (
    ("org_admin（无有效成员关系）", "acc-unbound", "no_binding"),
    ("未知角色", "acc-unknown", "no_role"),
)

ROLES = {
    "acc-platform": "platform_admin",
    "acc-ops": "ops",
    "acc-cost": "cost_admin",
    "acc-readonly": "internal_readonly",
    "acc-orgadmin": "org_admin",
    "acc-orgmember": "org_member",
    "acc-orgmember-team": "org_member",
    "acc-internalmember": "internal_member",
    "acc-internalmember-team": "internal_member",
    "acc-unbound": "org_admin",
    "acc-unknown": None,
}

EXPECTED_ENTRIES = {
    ("application", "app-alpha"): (True, 2),
    ("application", "app-off"): (False, 1),
    ("tool", "tool-alpha"): (True, 2),
    ("tool", "tool-off"): (False, 0),
}


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL
        );
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL,
            upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL,
            enabled INTEGER NOT NULL
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE admin_changes (
            change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT NOT NULL DEFAULT '',
            reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]',
            category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '',
            changes_json TEXT NOT NULL DEFAULT '[]'
        );
        INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);
        INSERT INTO endpoints VALUES (
            'e1','deepseek','deepseek-v4','openai_chat','deepseek-v4','https://api.deepseek.com/v1',
            'chat',10,1
        );
        INSERT INTO settings(key, value) VALUES ('usage.day_offset','+08:00');
        """
    )
    conn.commit()
    conn.close()


def _keys_db(path: Path, *, with_dictionary: bool = True, dictionary_columns: str | None = None) -> None:
    """身份库夹具：内部四角色 + 绑定范围角色（含无团队、有团队、无成员关系）。"""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
            name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal',
            login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active'
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member',
            enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
            team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
            enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
            default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT,
            allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,
            agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部','CC-01','张三','a@example.com');
        INSERT INTO organization_memberships VALUES ('acc-orgadmin','org-a','org_admin',1);
        INSERT INTO organization_memberships VALUES ('acc-orgmember','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acc-orgmember-team','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acc-internalmember','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acc-internalmember-team','org-a','org_member',1);
        INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
        INSERT INTO team_memberships VALUES ('tm-a','acc-orgmember-team','user',1);
        INSERT INTO team_memberships VALUES ('tm-a','acc-internalmember-team','user',1);
        INSERT INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1);
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('acc-orgmember','t1','internal','orgmember','成员','成员',1,'active');
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id, created_at, allowed_models, organization_id)
            VALUES ('k-live','t1','h-live',1,'legacy-proj','app-alpha','tool-alpha','2026-12-01T00:00:00Z','[]','org-a');
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id, created_at, allowed_models, organization_id)
            VALUES ('k-disabled','t1','h-disabled',0,NULL,'app-alpha',NULL,'2026-12-02T00:00:00Z','[]','org-a');
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id, created_at, allowed_models, organization_id)
            VALUES ('k-off-ref','t1','h-off-ref',1,NULL,'app-off','tool-alpha','2026-12-03T00:00:00Z','[]','org-a');
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id, created_at, allowed_models, organization_id)
            VALUES ('k-project-only','t1','h-project-only',1,'legacy-proj',NULL,NULL,'2026-12-04T00:00:00Z','[]','org-a');
        """
    )
    if with_dictionary:
        columns = dictionary_columns or "kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id)"
        conn.execute("CREATE TABLE dictionary_entries (" + columns + ")")
        conn.executemany(
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES (?,?,?,?,?)",
            [
                # 旧库项目行：读接口只返回应用 / 工具，不得把它当可维护字典类型列出来
                ("project", "legacy-proj", "t1", "旧项目", 1),
                ("application", "app-alpha", "t1", "应用甲", 1),
                ("application", "app-off", "t1", "停用应用", 0),
                ("tool", "tool-alpha", "t1", "工具甲", 1),
                ("tool", "tool-off", "t1", "停用工具", 0),
            ],
        )
    conn.commit()
    conn.close()


def _usage_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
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
        INSERT INTO usage_meta VALUES ('day_offset_minutes', '480');
        """
    )
    conn.commit()
    conn.close()


class DictionaryTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.admin = self.root / "admin.db"
        self.registry = self.root / "registry.db"
        self.keys = self.root / "keys.db"
        self.usage = self.root / "usage.db"
        _registry_db(self.registry)
        _keys_db(self.keys)
        _usage_db(self.usage)
        self.ctx = {
            "account_id": "acc-platform",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s1",
        }
        self._session_value = self.ctx
        self.roles = dict(ROLES)
        self.admin_calls: list[dict] = []

        async def fake_run_admin(doc, plan_only):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
            if plan_only:
                op = (doc.get("ops") or [{}])[0]
                target = "/".join(str(op.get(key) or "") for key in ("kind", "id") if op.get(key))
                return (
                    0,
                    {
                        "ok": True,
                        "changes": [{"op": op.get("op"), "id": target, "before": None, "after": None}],
                        "reload_required": False,
                    },
                    None,
                    None,
                )
            return (0, {"ok": True, "changes": [], "reload_required": False}, None, None)

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self._session_value),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.roles.get(account_id)),
            mock.patch.object(main, "_run_admin", new=fake_run_admin),
            mock.patch.object(main, "_plans", {}),
        ]
        for p in self.patches:
            p.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def use_account(self, account_id: str) -> None:
        self.ctx["account_id"] = account_id

    def entries_snapshot(self, db: Path | None = None) -> list[tuple]:
        conn = sqlite3.connect(db or self.keys)
        try:
            return conn.execute(
                "SELECT kind, id, tenant_id, name, enabled FROM dictionary_entries ORDER BY kind, id"
            ).fetchall()
        finally:
            conn.close()


class DictionaryReadScopeTests(DictionaryTestBase):
    async def test_internal_roles_see_all_entries_with_live_default_key_counts(self) -> None:
        for role, account in INTERNAL_ACCOUNTS:
            self.use_account(account)
            with self.subTest(role=role):
                res = await self.client.get("/api/dictionary")
                self.assertEqual(res.status_code, 200, res.text)
                body = res.json()
                self.assertIn("sampled_at", body)
                rows = {(row["kind"], row["id"]): row for row in body["entries"]}
                self.assertEqual(set(rows), set(EXPECTED_ENTRIES))
                for key, (enabled, count) in EXPECTED_ENTRIES.items():
                    self.assertIs(rows[key]["enabled"], enabled, key)
                    self.assertEqual(rows[key]["default_key_count"], count, key)
                    self.assertNotIn("tenant_id", rows[key], key)

                apps = await self.client.get("/api/dictionary?kind=application")
                self.assertEqual(apps.status_code, 200)
                self.assertEqual(
                    {(row["kind"], row["id"]) for row in apps.json()["entries"]},
                    {key for key in EXPECTED_ENTRIES if key[0] == "application"},
                )
                tools = await self.client.get("/api/dictionary?kind=tool")
                self.assertEqual(tools.status_code, 200)
                self.assertEqual(
                    {(row["kind"], row["id"]) for row in tools.json()["entries"]},
                    {key for key in EXPECTED_ENTRIES if key[0] == "tool"},
                )

        # 默认密钥引用数按 virtual_keys 的默认列实时统计：新条目从 0 开始，引用变化立刻反映，
        # 停用 / 吊销但未删除的密钥行（enabled=0）仍计数。
        self.use_account("acc-platform")
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('application','app-new','t1','新应用',1)"
        )
        conn.commit()
        conn.close()
        fresh = (await self.client.get("/api/dictionary?kind=application")).json()["entries"]
        self.assertEqual(next(row for row in fresh if row["id"] == "app-new")["default_key_count"], 0)
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_application_id, created_at, allowed_models) "
            "VALUES ('k-new-live','t1','h-new-live',1,'app-new','2026-12-05T00:00:00Z','[]')"
        )
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_application_id, created_at, allowed_models) "
            "VALUES ('k-new-disabled','t1','h-new-disabled',0,'app-new','2026-12-06T00:00:00Z','[]')"
        )
        conn.commit()
        conn.close()
        updated = (await self.client.get("/api/dictionary?kind=application")).json()["entries"]
        self.assertEqual(next(row for row in updated if row["id"] == "app-new")["default_key_count"], 2)

    async def test_bound_scope_roles_always_receive_empty_entries(self) -> None:
        for label, account in BOUND_ACCOUNTS:
            self.use_account(account)
            with self.subTest(role=label):
                full = await self.client.get("/api/dictionary")
                self.assertEqual(full.status_code, 200, full.text)
                body = full.json()
                self.assertEqual(body.get("entries"), [], f"{label}: 绑定范围角色不应看到条目")
                self.assertIn("sampled_at", body)
                for query in ("?kind=application", "?kind=tool"):
                    filtered = await self.client.get("/api/dictionary" + query)
                    self.assertEqual(filtered.status_code, 200, filtered.text)
                    self.assertEqual(filtered.json().get("entries"), [], f"{label}{query}")

    async def test_bound_roles_without_valid_binding_remain_forbidden(self) -> None:
        for label, account, reason in DENIED_READ_ACCOUNTS:
            self.use_account(account)
            with self.subTest(role=label):
                res = await self.client.get("/api/dictionary")
                self.assertEqual(res.status_code, 403, res.text)
                body = res.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "identity.read")
                self.assertEqual(body["reason"], reason)

    async def test_dictionary_read_failure_modes_and_unauthenticated(self) -> None:
        self.use_account("acc-platform")

        self._session_value = None
        try:
            unauth = await self.client.get("/api/dictionary")
        finally:
            self._session_value = self.ctx
        self.assertEqual(unauth.status_code, 401)

        with mock.patch.object(main, "KEYS_DB", ""):
            res = await self.client.get("/api/dictionary")
            self.assertEqual(res.status_code, 503)
            self.assertEqual(res.json()["error"], "keys_store_not_configured")

        with mock.patch.object(main, "KEYS_DB", str(self.root / "missing-keys.db")):
            res = await self.client.get("/api/dictionary")
            self.assertEqual(res.status_code, 503)
            self.assertEqual(res.json()["error"], "keys_store_not_configured")

        legacy = self.root / "legacy-keys.db"
        _keys_db(legacy, with_dictionary=False)
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            for account in ("acc-platform", "acc-orgadmin"):
                self.use_account(account)
                res = await self.client.get("/api/dictionary")
                self.assertEqual(res.status_code, 503, account)
                body = res.json()
                self.assertEqual(body["error"], "dictionary_not_ready", body)
                self.assertIn("dictionary_entries", body["detail"])
                self.assertIn("admin migrate --keys", body["detail"])

        partial = self.root / "partial-keys.db"
        _keys_db(partial, with_dictionary=False)
        conn = sqlite3.connect(partial)
        conn.execute("CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT)")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(partial)):
            res = await self.client.get("/api/dictionary")
            self.assertEqual(res.status_code, 503)
            self.assertEqual(res.json()["error"], "dictionary_not_ready")

        self.use_account("acc-platform")
        for bad in ("project", "region"):
            res = await self.client.get(f"/api/dictionary?kind={bad}")
            self.assertEqual(res.status_code, 422, bad)
            self.assertIn("只能是 application / tool", res.json()["detail"])

    async def test_dictionary_write_requires_platform_admin_and_injects_tenant(self) -> None:
        before = self.entries_snapshot()
        upsert = {
            "ops": [
                {
                    "op": "dictionary.upsert",
                    "kind": "application",
                    "id": "app-new",
                    "tenant_id": "t-evil",
                    "name": "新应用",
                }
            ],
            "reason": "越权测试",
        }
        disable = {
            "ops": [{"op": "dictionary.disable", "kind": "application", "id": "app-alpha"}],
            "reason": "越权测试",
        }
        for account in (
            "acc-ops",
            "acc-cost",
            "acc-readonly",
            "acc-orgadmin",
            "acc-orgmember",
            "acc-internalmember",
            "acc-unbound",
            "acc-unknown",
        ):
            self.use_account(account)
            with self.subTest(role=ROLES.get(account)):
                for payload in (upsert, disable):
                    res = await self.client.post("/api/change/plan", json=payload)
                    self.assertEqual(res.status_code, 403, res.text)
                    body = res.json()
                    self.assertEqual(body["error"], "forbidden")
                    self.assertEqual(body["action"], "identity.write")
        self.assertEqual(self.admin_calls, [])
        self.assertEqual(self.entries_snapshot(), before)

        self.use_account("acc-platform")
        res = await self.client.post("/api/change/plan", json=upsert)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertEqual(body["confirm"]["model_groups"], "不涉及（这份变更维护的是归属字典）")
        self.assertEqual(len(self.admin_calls), 1)
        self.assertTrue(self.admin_calls[0]["plan_only"])
        op = self.admin_calls[0]["doc"]["ops"][0]
        self.assertEqual(op["op"], "dictionary.upsert")
        self.assertEqual(op["kind"], "application")
        self.assertEqual(op["id"], "app-new")
        self.assertEqual(op["tenant_id"], "t1", "内置租户应由服务端注入，不能采用请求里的 tenant_id")
        self.assertIs(op.get("enabled", True), True, "未显式给 enabled 时由网关按默认启用处理")

        res_disable = await self.client.post("/api/change/plan", json=disable)
        self.assertEqual(res_disable.status_code, 200, res_disable.text)
        self.assertEqual(len(self.admin_calls), 2)
        disabled_op = self.admin_calls[1]["doc"]["ops"][0]
        self.assertEqual(disabled_op, {"op": "dictionary.disable", "kind": "application", "id": "app-alpha"})
        self.assertEqual(self.entries_snapshot(), before, "预览不得改动字典表")


class DictionaryChatLineTests(DictionaryTestBase):
    async def test_list_dictionary_tool_matches_read_api_and_filters(self) -> None:
        self.use_account("acc-platform")
        page = (await self.client.get("/api/dictionary")).json()["entries"]
        tool_result = chat_tools.tool_list_dictionary({})
        self.assertTrue(tool_result.get("ok"), tool_result)
        self.assertEqual(tool_result["entries"], page)
        self.assertEqual(tool_result["total"], len(page))

        apps = chat_tools.tool_list_dictionary({"kind": "application"})
        self.assertTrue(apps.get("ok"), apps)
        self.assertEqual(
            {(row["kind"], row["id"]) for row in apps["entries"]},
            {key for key in EXPECTED_ENTRIES if key[0] == "application"},
        )
        self.assertEqual(
            {(row["kind"], row["id"], row["default_key_count"]) for row in apps["entries"]},
            {(key[0], key[1], value[1]) for key, value in EXPECTED_ENTRIES.items() if key[0] == "application"},
        )

        for bad in ("project", "bogus"):
            rejected = chat_tools.tool_list_dictionary({"kind": bad})
            self.assertFalse(rejected.get("ok"), bad)
            self.assertIn("只能是 application / tool", rejected["error"])

        with mock.patch.object(main, "KEYS_DB", ""):
            no_store = chat_tools.tool_list_dictionary({})
            self.assertFalse(no_store.get("ok"))
            self.assertIn("身份库", no_store["error"])

        legacy = self.root / "legacy-chat-keys.db"
        _keys_db(legacy, with_dictionary=False)
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            not_ready = chat_tools.tool_list_dictionary({})
            self.assertFalse(not_ready.get("ok"))
            self.assertIn("dictionary_entries", not_ready["error"])
            self.assertIn("admin migrate --keys", not_ready["error"])

    async def test_chat_tool_visibility_and_readonly_boundaries(self) -> None:
        # 内部四角色：读工具可用；写表单仅平台超管可用（只读角色不可见、直接调用被拒）。
        for role, _account in INTERNAL_ACCOUNTS:
            with self.subTest(role=role):
                read_names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
                self.assertIn("list_dictionary", read_names, role)
                self.assertTrue(chat_routes._tool_allowed(role, "list_dictionary", {}), role)
                if role == "platform_admin":
                    self.assertIn("propose_dictionary_upsert", read_names)
                    self.assertIn("propose_dictionary_disable", read_names)
                else:
                    self.assertNotIn("propose_dictionary_upsert", read_names)
                    self.assertNotIn("propose_dictionary_disable", read_names)
                    for tool in ("propose_dictionary_upsert", "propose_dictionary_disable"):
                        self.assertFalse(chat_routes._tool_allowed(role, tool, {}), (role, tool))
                        denied = chat_routes.run_tool(tool, {"kind": "application", "id": "app-alpha"}, role=role)
                        self.assertFalse(denied.get("ok"), (role, tool))
                        self.assertIn("没有该工具权限", denied.get("error", ""))

        # 绑定范围角色进不了对话（chat.use 禁止），直接调用读写工具同样被拒。
        for role in ("org_admin", "org_member", "internal_member", "machine"):
            with self.subTest(role=role):
                self.assertFalse(perm.evaluate(role, "chat.use").allowed, role)
                self.assertFalse(chat_routes._tool_allowed(role, "list_dictionary", {}), role)
                denied = chat_routes.run_tool("list_dictionary", {}, role=role)
                self.assertFalse(denied.get("ok"), role)
                self.assertIn("没有该工具权限", denied.get("error", ""))

    async def test_dictionary_chat_forms_prefill_validate_and_match_read_line(self) -> None:
        self.use_account("acc-platform")
        form = chat_write.propose("dictionary_upsert", {"kind": "application", "id": "app-alpha"})
        self.assertTrue(form.get("ok"), form)
        self.assertEqual(form["prefill"]["kind"], "application")
        self.assertEqual(form["prefill"]["id"], "app-alpha")
        self.assertEqual(form["prefill"]["name"], "应用甲")
        self.assertIs(form["prefill"]["enabled"], True)
        kind_field = next(f for f in form["form"]["fields"] if f["name"] == "kind")
        self.assertEqual(kind_field["options"], [{"value": "application", "label": "应用"}, {"value": "tool", "label": "工具"}])
        self.assertEqual(kind_field["enum"], ["application", "tool"])

        disabled = chat_write.propose("dictionary_upsert", {"kind": "application", "id": "app-off"})
        self.assertTrue(disabled.get("ok"), disabled)
        self.assertIs(disabled["prefill"]["enabled"], False, "编辑停用条目必须保留停用状态")

        created = chat_write.propose("dictionary_upsert", {"kind": "tool", "id": "tool-new", "name": "新工具"})
        self.assertTrue(created.get("ok"), created)
        self.assertEqual(created["prefill"], {"kind": "tool", "id": "tool-new", "name": "新工具", "enabled": True})
        enabled_field = next(f for f in created["form"]["fields"] if f["name"] == "enabled")
        self.assertEqual(enabled_field.get("value"), "true")

        disable_form = chat_write.propose("dictionary_disable", {"kind": "application", "id": "app-alpha"})
        self.assertTrue(disable_form.get("ok"), disable_form)
        self.assertEqual(disable_form["prefill"]["id"], "app-alpha")
        self.assertIs(disable_form["prefill"]["enabled"], True)

        for args, needle in (
            ({"kind": "project", "id": "p1"}, "只能是 application / tool"),
            ({"kind": "bogus", "id": "x1"}, "只能是 application / tool"),
            ({"kind": "application"}, "要给归属字典条目编号"),
        ):
            rejected = chat_write.propose("dictionary_upsert", args)
            self.assertFalse(rejected.get("ok"), args)
            self.assertIn(needle, rejected["error"])
        for args, needle in (
            ({"kind": "project", "id": "p1"}, "只能是 application / tool"),
            ({"kind": "bogus", "id": "x1"}, "只能是 application / tool"),
            ({"kind": "application", "id": "missing"}, "没有这个"),
            ({"kind": "application", "id": "app-off"}, "已经停用"),
        ):
            rejected = chat_write.propose("dictionary_disable", args)
            self.assertFalse(rejected.get("ok"), args)
            self.assertIn(needle, rejected["error"])

        # 表单字段级校验：非法类型 / 编号（空格、超长）/ 超长名称被拒，合法两类通过。
        for values, needle in (
            ({"kind": "project", "id": "p1"}, "只能是 application / tool"),
            ({"kind": "bogus", "id": "x1"}, "只能是 application / tool"),
            ({"kind": "application", "id": "has space"}, "条目编号 非法"),
            ({"kind": "application", "id": "a" * 65}, "条目编号 非法"),
            ({"kind": "application", "id": "app-ok", "name": "长" * 65}, "名称 最长 64 个字"),
        ):
            errors = chat_write.validate_values("dictionary_upsert", values)
            self.assertTrue(errors, values)
            self.assertTrue(any(needle in message for message in errors), (values, errors))
        self.assertEqual(
            chat_write.validate_values("dictionary_upsert", {"kind": "application", "id": "app-ok", "name": "名" * 64}),
            [],
        )
        self.assertEqual(chat_write.validate_values("dictionary_upsert", {"kind": "tool", "id": "tool.ok/a:b_c-d", "name": "工具"}), [])

        # 老库未迁：写预填失败关闭并给迁移命令。
        legacy = self.root / "legacy-prefill-keys.db"
        _keys_db(legacy, with_dictionary=False)
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            old_upsert = chat_write.propose("dictionary_upsert", {"kind": "application", "id": "app-x"})
            self.assertFalse(old_upsert.get("ok"))
            self.assertIn("admin migrate --keys", old_upsert["error"])
            old_disable = chat_write.propose("dictionary_disable", {"kind": "application", "id": "app-x"})
            self.assertFalse(old_disable.get("ok"))
            self.assertIn("admin migrate --keys", old_disable["error"])

    async def test_dictionary_form_routes_enforce_validation_and_permissions(self) -> None:
        self.use_account("acc-platform")
        spec = await self.client.get("/api/forms/dictionary_upsert")
        self.assertEqual(spec.status_code, 200, spec.text)
        fields = {field["name"]: field for field in spec.json()["fields"]}
        self.assertEqual(fields["kind"]["enum"], ["application", "tool"])
        self.assertEqual(fields["kind"]["options"], [{"value": "application", "label": "应用"}, {"value": "tool", "label": "工具"}])

        ok = await self.client.post(
            "/api/forms/validate",
            json={"kind": "dictionary_upsert", "values": {"kind": "application", "id": "app-new", "name": "新应用", "enabled": "true"}},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        for values, needle in (
            ({"kind": "project", "id": "p1"}, "只能是 application / tool"),
            ({"kind": "bogus", "id": "x1"}, "只能是 application / tool"),
            ({"kind": "application", "id": "has space"}, "条目编号 非法"),
            ({"kind": "application", "id": "a" * 65}, "条目编号 非法"),
            ({"kind": "application", "id": "app-ok", "name": "长" * 65}, "名称 最长 64 个字"),
        ):
            rejected = await self.client.post("/api/forms/validate", json={"kind": "dictionary_upsert", "values": values})
            self.assertEqual(rejected.status_code, 422, (values, rejected.text))
            self.assertEqual(rejected.json()["error"], "form_validation_failed")
            self.assertIn(needle, rejected.json()["detail"])

        before = self.entries_snapshot()
        for account in ("acc-ops", "acc-cost", "acc-readonly", "acc-orgadmin", "acc-orgmember", "acc-internalmember"):
            self.use_account(account)
            with self.subTest(role=ROLES.get(account)):
                denied_spec = await self.client.get("/api/forms/dictionary_upsert")
                self.assertEqual(denied_spec.status_code, 403, denied_spec.text)
                denied_validate = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "dictionary_upsert", "values": {"kind": "application", "id": "app-new"}},
                )
                self.assertEqual(denied_validate.status_code, 403, denied_validate.text)
        self.assertEqual(self.entries_snapshot(), before)

    async def test_a2ui_dictionary_card_does_not_present_project_kind(self) -> None:
        blocks, _warnings = chat_a2ui.blocks_for_tool(
            "list_dictionary",
            {
                "ok": True,
                "total": 3,
                "entries": [
                    {"kind": "application", "id": "app-alpha", "name": "应用甲", "enabled": True, "default_key_count": 2},
                    {"kind": "tool", "id": "tool-off", "name": "停用工具", "enabled": False, "default_key_count": 0},
                    {"kind": "project", "id": "legacy-proj", "name": "旧项目", "enabled": True, "default_key_count": 1},
                ],
            },
            "call-1",
        )
        self.assertEqual(len(blocks), 1)
        block = blocks[0]
        payload = json.dumps(block, ensure_ascii=False)
        self.assertIn("归属字典", payload)
        self.assertIn("应用", payload)
        self.assertIn("工具", payload)
        self.assertIn("默认密钥数", payload)
        table = block.get("table") or block.get("props") or block
        rows = table.get("rows") if isinstance(table, dict) else None
        self.assertIsInstance(rows, list, block)
        by_id = {row[1]: row for row in rows}
        self.assertEqual(by_id["app-alpha"][0], "应用")
        self.assertEqual(by_id["tool-off"][0], "工具")
        self.assertNotEqual(by_id["legacy-proj"][0], "项目", "project 不再是归属字典类型，卡片不得显示为项目")
        for row in rows:
            self.assertNotIn("项目", row[0], row)
        # 状态与引用数仍照常呈现
        self.assertEqual(by_id["app-alpha"][3], "启用")
        self.assertEqual(by_id["app-alpha"][4], "2")
        self.assertEqual(by_id["tool-off"][3], "停用")

    async def test_dictionary_disable_form_description_only_mentions_application_and_tool(self) -> None:
        spec = chat_write.form_spec("dictionary_disable", {})
        description = spec["description"]
        self.assertNotIn("默认项目", description)
        self.assertIn("应用", description)
        self.assertIn("工具", description)
        upsert_spec = chat_write.form_spec("dictionary_upsert", {})
        self.assertNotIn("项目", upsert_spec["description"])
        self.assertIn("应用", upsert_spec["description"])
        self.assertIn("工具", upsert_spec["description"])

    async def test_readme_dictionary_wording_only_presents_application_and_tool(self) -> None:
        readme = (ADMIN_ROOT / "README.md").read_text(encoding="utf-8")
        for stale in ("项目 / 应用 / 工具三类", "项目、应用、工具三类", "项目/应用/工具三类"):
            self.assertNotIn(stale, readme, "README 不应再把项目列为可维护的归属字典类型：" + stale)
        dictionary_lines = [line for line in readme.splitlines() if "字典" in line]
        self.assertTrue(dictionary_lines, "README 应有归属字典说明")
        active = "\n".join(
            line for line in dictionary_lines if "2026-" not in line
        )
        self.assertNotIn("三类条目", active)
        self.assertIn("应用 / 工具", active)
        # 带日期的历史记录保留事实，并写明 v5 曾含项目、v14 起移除、项目已走 projects 表。
        history = [line for line in dictionary_lines if "2026-" in line or "check-dictionary" in line]
        evolved = [
            line
            for line in history
            if re.search(r"v14", line) and "projects" in line and re.search(r"v5|曾含|移[除走]", line)
        ]
        self.assertTrue(evolved, "README 历史记录应写明 v5 曾含项目、v14 起移除、项目已走 projects 表")

    async def test_existing_chat_api_dictionary_tool_still_declared_and_dispatched(self) -> None:
        # 回归守卫：对话读工具声明与分发保持存在，动作映射仍为 identity.read。
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("list_dictionary"), "identity.read")
        self.assertEqual(perm.WRITE_KIND_ACTIONS.get("dictionary_upsert"), "identity.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS.get("dictionary_disable"), "identity.write")
        result = chat_tools.dispatch("list_dictionary", {}, role="platform_admin")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual({row["kind"] for row in result["entries"]}, {"application", "tool"})


if __name__ == "__main__":
    unittest.main()
