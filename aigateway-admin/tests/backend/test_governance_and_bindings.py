"""账号数据范围绑定与 V1.2 治理路由单测（bindings / model-groups / quotas / routing-policy / denied-requests）。"""

from __future__ import annotations

import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.system import catalog_governance as governance

PASSWORD = "StrongPassw0rd!"


class FakeGatewayResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeGatewayClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        self.calls.append((url, headers, None))
        return FakeGatewayResponse(
            200,
            {
                "loaded_at": "2026-12-30T00:00:00Z",
                "in_sync": True,
                "changed_categories": [],
                "db_error_text": None,
            },
        )

    async def post(self, url, headers=None, json=None):
        self.calls.append((url, headers, json))
        return self.response


class GovernanceTestBase(unittest.IsolatedAsyncioTestCase):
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
        self.perm.set_role(root_acc["id"], "platform_admin", updated_by="test")
        self.root_id = root_acc["id"]
        ext_acc, ext_invite = self.store.create_account("ext", "external", "外部", created_by=self.root_id)
        self.store.accept_invite(ext_invite["token"], PASSWORD)
        self.ext_id = ext_acc["id"]

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                priority INTEGER, enabled INTEGER
            );
            CREATE TABLE model_groups (
                id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER,
                default_context_window INTEGER, default_max_output_tokens INTEGER,
                sort_strategy TEXT, sort_order INTEGER
            );
            CREATE TABLE model_group_visibility (model_group_id TEXT, org_id TEXT);
            CREATE TABLE quota_policies (
                id TEXT PRIMARY KEY, scope_kind TEXT, scope_id TEXT, period TEXT,
                max_requests INTEGER, max_tokens INTEGER, max_amount_micros INTEGER,
                max_concurrency INTEGER, rpm INTEGER, tpm INTEGER
            );
            INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha','openai_chat',10,1);
            INSERT INTO endpoints VALUES ('e2','deepseek','m-beta','anthropic_messages',5,1);
            INSERT INTO model_groups VALUES ('m-alpha','Alpha','说明',1,64000,4096,'priority',1);
            INSERT INTO model_group_visibility VALUES ('m-alpha','org-a');
            INSERT INTO quota_policies VALUES ('q1','org','org-a','month',100,100000,NULL,NULL,NULL,NULL);
            """
        )
        conn.execute(
            "INSERT INTO settings(key, value) VALUES ('routing.policy', ?)",
            ('{"failover_enabled": true, "candidate_order": ["e1"]}',),
        )
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER, status TEXT);
            CREATE TABLE IF NOT EXISTS organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER, PRIMARY KEY (user_id, organization_id));
            CREATE TABLE IF NOT EXISTS teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER);
            CREATE TABLE IF NOT EXISTS team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER, PRIMARY KEY (team_id, user_id));
            CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER);
            CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER, kill_switch INTEGER DEFAULT 0);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER DEFAULT 0);
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');
            INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部');
            INSERT INTO agents VALUES ('agent-a','t1','Agent A',1,0);
            INSERT INTO agents VALUES ('agent-off','t1','Agent Off',0,0);
            INSERT INTO organizations VALUES ('org-off','t1','external',0,'停用组织');
            INSERT INTO users VALUES ('sub-1','t1','internal','alice','alice','alice',1,'active');
            INSERT INTO organization_memberships VALUES ('sub-1','org-a','org_member',1);
            INSERT INTO dictionary_entries VALUES ('application','app1','t1','应用一',1);
            INSERT INTO dictionary_entries VALUES ('tool','tool1','t1','工具一',1);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('k1','t1','h1',1,'sub-1','org-a',0);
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
                not_captured INTEGER, last_ts TEXT,
                PRIMARY KEY(day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
            );
            CREATE TABLE rejected_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
                status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT,
                client_id TEXT, detail TEXT
            );
            INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
            """
        )
        # 用量日期取相对当前 UTC 日（read_quotas 按当前周期汇总），避免跨日/跨月后固定日期不在当前周期。
        usage_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO usage_daily VALUES (?, 'org-a','internal','p1','app1','k1','m-alpha','deepseek','e1',200,5,0,0,50,20,0,0,?)",
            (usage_day, usage_day + "T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO rejected_requests(ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail) "
            "VALUES (?,'r1','/v1/chat/completions',429,'quota_exceeded','agw-abcd','127.0.0.1','c1','{}')",
            (usage_day + "T01:00:00Z",),
        )
        conn.execute(
            "INSERT INTO rejected_requests(ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail) "
            "VALUES (?,'r2','/v1/chat/completions',401,'key_expired','agw-efgh','127.0.0.1','c2','{}')",
            (usage_day + "T02:00:00Z",),
        )
        conn.commit(); conn.close()

        self.ctx = {"account_id": self.root_id, "login_name": "root", "display_name": "Root",
                    "kind": "internal", "session_id": "s1"}
        self.role = "platform_admin"
        self.fake_client = FakeGatewayClient(FakeGatewayResponse(200, {"ok": True, "routes": []}))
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
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            mock.patch.object(main, "_gateway_client", side_effect=lambda timeout=10.0: self.fake_client),
        ]
        for p in self.patches:
            p.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    def _role_of(self, account_id=None):
        if not account_id:
            return self.role
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
            return stored
        derived = bindings.derived_org_role(main, account_id)
        return derived if derived is not None else stored

    async def asyncTearDown(self):
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()


class BindingsTests(GovernanceTestBase):
    async def test_membership_scope_and_legacy_bindings_ignored(self):
        # 旧绑定表即使有行也不再决定范围
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS admin_account_bindings (account_id TEXT PRIMARY KEY, org_id TEXT, scope_kind TEXT, project_ids_json TEXT, role TEXT, created_by TEXT, created_at TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO admin_account_bindings VALUES (?, 'org-b', 'org', '[]', 'org_admin', 'test', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z')",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS teams (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
                name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT,
                project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS organization_memberships (
                user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE IF NOT EXISTS team_memberships (
                team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
            );
            INSERT OR IGNORE INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
            INSERT OR IGNORE INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1);
            INSERT OR IGNORE INTO projects VALUES ('p-b','t1',NULL,NULL,'项目 B',NULL,1);
            """
        )
        conn.commit(); conn.close()

        ext_ctx = {"account_id": self.ext_id, "login_name": "ext", "display_name": "外部", "kind": "external"}
        scope = bindings.scope_for_ctx(main, ext_ctx)
        self.assertTrue(scope.get("invalid"))
        self.assertFalse(bindings.bound_ok(main, self.ext_id))
        self.assertEqual(bindings.scope_filters(scope), {"org": "__no_permission__"})
        self.assertIsNone(bindings.effective_binding(main, self.ext_id))

        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO organization_memberships VALUES (?,'org-a','org_admin',1)",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        # 外部账号没有 admin_account_roles 行，角色由启用中的组织成员关系推出
        self.assertEqual(main._role_of(self.ext_id), "org_admin")
        scope = bindings.scope_for_ctx(main, ext_ctx)
        self.assertFalse(scope["unrestricted"])
        self.assertEqual(scope["org_ids"], ["org-a"])
        self.assertEqual(scope["projects"], None)
        self.assertTrue(bindings.bound_ok(main, self.ext_id))
        self.assertTrue(bindings.can_see_org(scope, "org-a"))
        self.assertFalse(bindings.can_see_org(scope, "org-b"))
        self.assertTrue(bindings.can_see_project(scope, "p-any"))
        self.assertEqual(bindings.scope_filters(scope), {"org": "org-a"})
        effective = bindings.effective_binding(main, self.ext_id)
        self.assertEqual(effective["org_id"], "org-a")
        self.assertEqual(effective["role"], "org_admin")

        # org_member 加入团队后，读范围收窄到项目
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE organization_memberships SET user_role='org_member' WHERE user_id=? AND organization_id='org-a'",
            (self.ext_id,),
        )
        conn.execute("INSERT INTO team_memberships VALUES ('tm-a',?,'admin',1)", (self.ext_id,))
        conn.commit(); conn.close()
        self.assertEqual(main._role_of(self.ext_id), "org_member")
        scope = bindings.scope_for_ctx(main, ext_ctx)
        self.assertEqual(scope["projects"], ["p-a"])
        self.assertTrue(bindings.can_see_project(scope, "p-a"))
        self.assertFalse(bindings.can_see_project(scope, "p-b"))
        self.assertEqual(bindings.scope_filters(scope), {"org": "org-a", "project": ["p-a"]})
        self.assertEqual(scope["role"], "org_member")

        # 多组织：两个组织都在范围内；成员关系或组织停用失败关闭
        conn = sqlite3.connect(self.keys)
        conn.execute("INSERT INTO organization_memberships VALUES (?,'org-b','org_member',1)", (self.ext_id,))
        conn.commit(); conn.close()
        scope = bindings.scope_for_ctx(main, ext_ctx)
        self.assertEqual(scope["org_ids"], ["org-a", "org-b"])
        self.assertTrue(bindings.can_see_org(scope, "org-b"))
        self.assertEqual(bindings.scope_filters(scope)["org"], ["org-a", "org-b"])
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET enabled=0 WHERE id='org-b'")
        conn.commit(); conn.close()
        scope = bindings.scope_for_ctx(main, ext_ctx)
        self.assertEqual(scope["org_ids"], ["org-a"])
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET enabled=1 WHERE id='org-b'")
        conn.execute("UPDATE organization_memberships SET enabled=0 WHERE user_id=? AND organization_id='org-a'", (self.ext_id,))
        conn.commit(); conn.close()
        scope = bindings.scope_for_ctx(main, ext_ctx)
        self.assertEqual(scope["org_ids"], ["org-b"])
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organization_memberships SET enabled=0 WHERE user_id=?", (self.ext_id,))
        conn.commit(); conn.close()
        self.assertTrue(bindings.scope_for_ctx(main, ext_ctx).get("invalid"))

        # 旧绑定接口已下线
        listed = await self.client.get("/api/auth/bindings")
        self.assertIn(listed.status_code, (403, 404))
        legacy = await self.client.post(
            f"/api/auth/accounts/{self.ext_id}/binding",
            json={"org_id": "org-a", "role": "org_admin"},
        )
        self.assertIn(legacy.status_code, (403, 404))


class AuthEventsScopeTests(GovernanceTestBase):
    async def test_org_admin_only_sees_events_of_org_members(self):
        self.store.record_auth_event(
            "login_success", actor_id=self.ext_id, target_account_id=self.ext_id, login_name="ext",
            source_ip="127.0.0.1", method="password", result="success", detail={"session_id": "s-ext"},
        )
        self.store.record_auth_event(
            "login_success", actor_id=self.root_id, target_account_id=self.root_id, login_name="root",
            source_ip="127.0.0.1", method="password", result="success", detail={"session_id": "s-root"},
        )
        self.store.record_auth_event(
            "account_created", actor_id=self.root_id, target_account_id="sub-1", login_name="alice",
            source_ip="127.0.0.1", method="account_create", result="success", detail={"kind": "internal"},
        )
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?, 'org-a', 'org_admin', 1)",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        self.ctx = {"account_id": self.ext_id, "login_name": "ext", "display_name": "外部",
                    "kind": "external", "session_id": "s-ext"}
        self.assertEqual(main._role_of(self.ext_id), "org_admin")

        response = await self.client.get("/api/auth/events")
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["events"]
        seen = {(row["event"], row["login_name"]) for row in rows}
        self.assertIn(("login_success", "ext"), seen)
        self.assertIn(("account_created", "alice"), seen)
        self.assertNotIn(("login_success", "root"), seen)

        foreign = await self.client.get(f"/api/auth/events?event=login_success&account_id={self.root_id}")
        self.assertEqual(foreign.status_code, 200, foreign.text)
        self.assertEqual(foreign.json()["events"], [])

        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE organization_memberships SET enabled=0 WHERE user_id=? AND organization_id='org-a'",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        denied = await self.client.get("/api/auth/events")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["action"], "audit.read")
        self.assertIn(denied.json()["reason"], ("no_binding", "no_role"))


class GovernanceRoutesTests(GovernanceTestBase):
    async def test_read_governance_routes(self):
        groups = await self.client.get("/api/model-groups")
        self.assertEqual(groups.status_code, 200, groups.text)
        by_id = {g["id"]: g for g in groups.json()["model_groups"]}
        self.assertEqual(by_id["m-alpha"]["display_name"], "Alpha")
        self.assertEqual(by_id["m-alpha"]["visible_orgs"], ["org-a"])
        self.assertEqual(by_id["m-beta"]["configured"], False)
        self.assertIn("org-a", {o["id"] for o in groups.json()["organizations"]})

        quotas = await self.client.get("/api/quotas")
        self.assertEqual(quotas.status_code, 200, quotas.text)
        policy = quotas.json()["policies"][0]
        self.assertEqual(policy["id"], "q1")
        self.assertEqual(policy["usage"]["requests"], 5)
        self.assertEqual(policy["used_percent"], 5.0)

        routing = await self.client.get("/api/routing-policy")
        self.assertEqual(routing.status_code, 200, routing.text)
        self.assertTrue(routing.json()["available"])
        self.assertTrue(routing.json()["routing"]["failover_enabled"])
        self.assertEqual([e["id"] for e in routing.json()["endpoints"]], ["e1", "e2"])

        denied = await self.client.get("/api/denied-requests")
        self.assertEqual(denied.status_code, 200, denied.text)
        self.assertEqual(len(denied.json()["rejected"]), 2)
        filtered_status = await self.client.get("/api/denied-requests?status_code=429")
        self.assertEqual([r["request_id"] for r in filtered_status.json()["rejected"]], ["r1"])
        filtered_reason = await self.client.get("/api/denied-requests?reason=key_expired")
        self.assertEqual([r["request_id"] for r in filtered_reason.json()["rejected"]], ["r2"])
        self.assertEqual((await self.client.get("/api/denied-requests?status_code=500")).status_code, 422)
        self.assertEqual((await self.client.get("/api/denied-requests?limit=0")).status_code, 422)

        self.role = "org_member"
        with mock.patch.object(main, "_role_of", return_value="org_member"):
            forbidden = await self.client.get("/api/denied-requests")
        self.assertEqual(forbidden.status_code, 403)

        with mock.patch.object(main, "USAGE_DB", ""):
            no_usage = await self.client.get("/api/denied-requests")
            self.assertEqual(no_usage.status_code, 503)
            self.assertEqual(no_usage.json()["error"], "usage_store_not_configured")

    async def test_quotas_filtered_by_bound_org_scope(self):
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "INSERT INTO quota_policies VALUES ('q2','org','org-b','month',200,200000,NULL,NULL,NULL,NULL)"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER, PRIMARY KEY (user_id, organization_id))"
        )
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships VALUES (?,'org-a','org_admin',1)",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        self.ctx = {"account_id": self.ext_id, "login_name": "ext", "display_name": "外部", "kind": "external"}
        scoped = await self.client.get("/api/quotas")
        self.assertEqual(scoped.status_code, 200, scoped.text)
        self.assertEqual([p["id"] for p in scoped.json()["policies"]], ["q1"])
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE organization_memberships SET organization_id='org-b' WHERE user_id=?",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        scoped_b = await self.client.get("/api/quotas")
        self.assertEqual(scoped_b.status_code, 200, scoped_b.text)
        self.assertEqual([p["id"] for p in scoped_b.json()["policies"]], ["q2"])
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organization_memberships SET enabled=0 WHERE user_id=?", (self.ext_id,))
        conn.commit(); conn.close()
        self.assertEqual(governance.filter_quotas_for_scope(main, self.ctx, [
            {"id": "q1", "scope_kind": "org", "scope_id": "org-a"}
        ]), [])

    async def test_sync_spend_and_route_preview(self):
        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            no_token = await self.client.post("/api/quotas/sync-spend")
            self.assertEqual(no_token.status_code, 503)
            no_token_preview = await self.client.post("/api/routes/preview", json={"model": "m-alpha"})
            self.assertEqual(no_token_preview.status_code, 503)

        synced = await self.client.post("/api/quotas/sync-spend")
        self.assertEqual(synced.status_code, 200, synced.text)
        self.assertEqual(synced.json()["synced"], 1)
        self.assertTrue(self.fake_client.calls[-1][0].endswith("/admin/quota-spend"))
        self.assertEqual(self.fake_client.calls[-1][2]["entries"][0]["spent_micros"], 0)

        bad_json = await self.client.post("/api/routes/preview", content="not json")
        self.assertEqual(bad_json.status_code, 422)
        missing_model = await self.client.post("/api/routes/preview", json={})
        self.assertEqual(missing_model.status_code, 422)
        bad_format = await self.client.post("/api/routes/preview", json={"model": "m-alpha", "entry_format": "bad"})
        self.assertEqual(bad_format.status_code, 422)
        missing_key = await self.client.post("/api/routes/preview", json={"model": "m-alpha", "key_id": "nope"})
        self.assertEqual(missing_key.status_code, 404)
        ok = await self.client.post("/api/routes/preview", json={"model": "m-alpha", "key_id": "k1"})
        self.assertEqual(ok.status_code, 200, ok.text)
        payload = self.fake_client.calls[-1][2]
        self.assertEqual(payload["model"], "m-alpha")
        self.assertEqual(payload["org_id"], "org-a")

        self.fake_client = FakeGatewayClient(FakeGatewayResponse(502, {"error": "gateway_down"}))
        rejected = await self.client.post("/api/routes/preview", json={"model": "m-alpha"})
        self.assertEqual(rejected.status_code, 502)

    def test_validate_v12_ops(self):
        kw = dict(registry_db=str(self.registry), keys_db=str(self.keys), admin_db=str(self.admin), usage_db=str(self.usage))
        self.assertIn("单独成文档", governance.validate_v12_ops(
            [{"op": "quota.upsert"}, {"op": "provider.upsert"}], **kw
        ))
        self.assertIn("操作必须是对象", governance.validate_v12_ops(["not dict"], **kw))
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "selected", "visible_orgs": ["org-a"]}], **kw
        ))
        self.assertIn("至少要有一个组织", governance.validate_v12_ops(
            [{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "selected", "visible_orgs": []}], **kw
        ))
        self.assertIn("可见组织不存在", governance.validate_v12_ops(
            [{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "selected", "visible_orgs": ["nope"]}], **kw
        ))
        self.assertIn("可见组织已停用", governance.validate_v12_ops(
            [{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "selected", "visible_orgs": ["org-off"]}], **kw
        ))
        self.assertIn("模型组在登记里不存在", governance.validate_v12_ops(
            [{"op": "model_group.upsert", "id": "nope"}], **kw
        ))
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month"}], **kw
        ))
        self.assertIn("密钥不存在", governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "key", "scope_id": "nope"}], **kw
        ))
        self.assertIn("配额对象项目不存在", governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "project", "scope_id": "nope"}], **kw
        ))
        self.assertIn("类型非法", governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "weird", "scope_id": "x"}], **kw
        ))
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "key.create", "allowed_models": ["m-alpha"]}], **kw
        ))
        self.assertIn("可用模型不存在", governance.validate_v12_ops(
            [{"op": "key.create", "allowed_models": ["nope"]}], **kw
        ))
        self.assertIn("可用模型不存在", governance.validate_v12_ops(
            [{"op": "key.set_allowed_models", "allowed_models": ["nope"]}], **kw
        ))
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "team.upsert", "id": "team-models", "models": ["m-alpha"]}], **kw
        ))
        self.assertIn("可用模型不存在", governance.validate_v12_ops(
            [{"op": "team.upsert", "id": "team-models", "models": ["nope"]}], **kw
        ))
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "project.upsert", "id": "proj-models", "models": ["m-alpha"]}], **kw
        ))
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "org.upsert", "id": "org-models", "models": ["m-alpha"]}], **kw
        ))
        self.assertIn("可用模型不存在", governance.validate_v12_ops(
            [{"op": "org.upsert", "id": "org-models", "models": ["nope"]}], **kw
        ))
        self.assertIn("可用模型不存在", governance.validate_v12_ops(
            [{"op": "project.upsert", "id": "proj-models", "models": ["nope"]}], **kw
        ))
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "setting.upsert", "key": "routing.policy", "value": '{"candidate_order": ["e1"]}'}], **kw
        ))
        self.assertIn("候选顺序里的接入点不存在", governance.validate_v12_ops(
            [{"op": "setting.upsert", "key": "routing.policy", "value": '{"candidate_order": ["nope"]}'}], **kw
        ))
        kw_no_keys = {**kw, "keys_db": ""}
        self.assertIn("身份库不可读", governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a"}], **kw_no_keys
        ))
        self.assertIn("身份库不可读", governance.validate_v12_ops(
            [{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "selected", "visible_orgs": ["org-a"]}],
            **kw_no_keys
        ))

    def test_read_settings_handles_bad_json(self):
        conn = sqlite3.connect(self.registry)
        conn.execute("UPDATE settings SET value='not json' WHERE key='routing.policy'")
        conn.commit(); conn.close()
        settings = governance.read_registry_settings(str(self.registry))
        self.assertTrue(settings["available"])
        self.assertEqual(settings["routing"], governance.DEFAULT_ROUTING_POLICY)
        self.assertEqual(governance.read_registry_settings(""), {
            "available": False, "routing": dict(governance.DEFAULT_ROUTING_POLICY),
            "timing": dict(governance.DEFAULT_TIMING), "circuit": dict(governance.DEFAULT_CIRCUIT), "raw": {},
        })
        self.assertEqual(governance.read_model_groups(""), [])
        self.assertEqual(governance.read_quotas("", None, None), [])


class ScopedWriteScopeTests(GovernanceTestBase):
    async def test_org_admin_writes_are_scoped_to_bound_org(self):
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS teams (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
                name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT,
                project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS organization_memberships (
                user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
            );
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1);
            INSERT INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1);
            INSERT INTO projects VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1);
            -- #101 Q2：用户目标前置校验要求目标用户在所选组织有成员关系记录；补 u1 与 org-a 成员关系，保持本用例只验证范围守卫。
            INSERT OR IGNORE INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u1','t1','internal','u1','u1','u1',1,'active');
            INSERT OR IGNORE INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('u1','org-a','org_member',1);
            INSERT OR IGNORE INTO dictionary_entries VALUES ('project','p-a','t1','项目 A',1);
            CREATE TABLE IF NOT EXISTS virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT,
                project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, project_id)
                VALUES ('k-a','t1','h-a',1,'tm-a','p-a');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, project_id)
                VALUES ('k-b','t1','h-b',1,'tm-b','p-b');
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships VALUES (?,'org-a','org_admin',1)",
            (self.ext_id,),
        )
        conn.commit()
        conn.close()
        ext_ctx = {"account_id": self.ext_id, "login_name": "ext", "kind": "external"}

        allowed = [
            {"op": "team.upsert", "id": "tm-new", "organization_id": "org-a"},
            {"op": "team.upsert", "id": "tm-a", "organization_id": "org-a"},
            {"op": "team.disable", "id": "tm-a"},
            {"op": "team.enable", "id": "tm-a"},
            {"op": "team.member.upsert", "team_id": "tm-a", "user_id": self.ext_id},
            {"op": "team.member.remove", "team_id": "tm-a", "user_id": self.ext_id},
            {"op": "project.upsert", "id": "p-new", "team_id": "tm-a"},
            {"op": "project.disable", "id": "p-a"},
            {"op": "team.delete", "id": "tm-a"},
            {"op": "project.delete", "id": "p-a"},
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.create", "user_id": "u1", "organization_id": "org-a"},
            {"op": "key.revoke", "id": "k-a"},
            {"op": "key.set_note", "id": "k-a", "note": "组织管理员可改"},
        ]
        for op in allowed:
            denied = main._check_ops_permission(ext_ctx, [op])
            self.assertIsNone(denied, f"{op} 应允许")

        denied_ops = [
            {"op": "team.upsert", "id": "tm-b", "organization_id": "org-b"},
            {"op": "team.upsert", "id": "tm-a", "organization_id": "org-b"},
            {"op": "team.upsert", "id": "tm-new", "organization_id": "org-b"},
            {"op": "team.upsert", "id": "tm-new"},
            {"op": "team.disable", "id": "tm-b"},
            {"op": "team.member.upsert", "team_id": "tm-a", "user_id": "stranger"},
            {"op": "team.member.upsert", "team_id": "tm-b", "user_id": self.ext_id},
            {"op": "project.upsert", "id": "p-new", "team_id": "tm-b"},
            {"op": "project.disable", "id": "p-b"},
            {"op": "team.delete", "id": "tm-b"},
            {"op": "project.delete", "id": "p-b"},
            {"op": "user.upsert", "id": "u-x"},
            {"op": "key.create", "team_id": "tm-b", "service_account": True},
            {"op": "key.create", "user_id": "u1", "organization_id": "org-b"},
            {"op": "key.create", "user_id": "u1"},
            {"op": "key.revoke", "id": "k-b"},
            {"op": "key.set_note", "id": "k-b", "note": "越权"},
        ]
        for op in denied_ops:
            denied = main._check_ops_permission(ext_ctx, [op])
            self.assertIsNotNone(denied, f"{op} 应被拒绝")
            self.assertEqual(denied.status_code, 403)

        # 平台超管不受组织范围限制
        self.assertIsNone(
            main._check_ops_permission(
                self.ctx, [{"op": "team.upsert", "id": "tm-b", "organization_id": "org-b"}]
            )
        )


class TeamAdminScopeTests(GovernanceTestBase):
    async def test_team_admin_can_only_manage_own_team_members_and_projects(self):
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS teams (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
                name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT,
                project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS organization_memberships (
                user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE IF NOT EXISTS team_memberships (
                team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
            );
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1);
            INSERT INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1);
            INSERT INTO projects VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1);
            CREATE TABLE IF NOT EXISTS virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT,
                project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, project_id)
                VALUES ('k-a','t1','h-a',1,'tm-a','p-a');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, project_id)
                VALUES ('k-b','t1','h-b',1,'tm-b','p-b');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id)
                VALUES ('k-personal','t1','h-p',1,'member-x');
            """
        )
        member_acc, _ = self.store.create_account(
            "teamlead", "external", "团队管理员", created_by=self.root_id, invite=False
        )
        member_id = member_acc["id"]
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships VALUES (?,'org-a','org_admin',1)",
            (self.ext_id,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships VALUES (?,'org-a','org_member',1)",
            (member_id,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships VALUES ('tm-a',?,'admin',1)",
            (member_id,),
        )
        conn.commit()
        conn.close()
        ctx = {"account_id": member_id, "login_name": "teamlead", "kind": "external"}

        allowed = [
            {"op": "team.member.upsert", "team_id": "tm-a", "user_id": self.ext_id},
            {"op": "team.member.remove", "team_id": "tm-a", "user_id": self.ext_id},
            {"op": "project.upsert", "id": "p-new", "team_id": "tm-a"},
            {"op": "project.disable", "id": "p-a"},
            {"op": "project.delete", "id": "p-a"},
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.revoke", "id": "k-a"},
            {"op": "key.set_note", "id": "k-a", "note": "团队管理员可改"},
        ]
        for op in allowed:
            self.assertIsNone(main._check_ops_permission(ctx, [op]), f"{op} 应允许")
        denied_ops = [
            {"op": "team.upsert", "id": "tm-a", "organization_id": "org-a"},
            {"op": "team.disable", "id": "tm-a"},
            {"op": "team.member.upsert", "team_id": "tm-b", "user_id": self.ext_id},
            {"op": "project.upsert", "id": "p-new", "team_id": "tm-b"},
            {"op": "project.disable", "id": "p-b"},
            {"op": "team.delete", "id": "tm-a"},
            {"op": "project.delete", "id": "p-b"},
            {"op": "key.create", "team_id": "tm-b", "service_account": True},
            {"op": "key.create", "user_id": "member-x"},
            {"op": "key.revoke", "id": "k-b"},
            {"op": "key.set_note", "id": "k-a2", "note": "不存在"},
            {"op": "key.revoke", "id": "k-personal"},
        ]
        for op in denied_ops:
            denied = main._check_ops_permission(ctx, [op])
            self.assertIsNotNone(denied, f"{op} 应被拒绝")
            self.assertEqual(denied.status_code, 403)

        # 团队管理员身份停了之后，本团队维护也被拒
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE team_memberships SET enabled=0 WHERE team_id='tm-a' AND user_id=?",
            (member_id,),
        )
        conn.commit()
        conn.close()
        self.assertIsNotNone(
            main._check_ops_permission(
                ctx, [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": self.ext_id}]
            )
        )
        self.assertIsNotNone(
            main._check_ops_permission(
                ctx, [{"op": "project.upsert", "id": "p-new", "team_id": "tm-a"}]
            )
        )
        self.assertIsNotNone(
            main._check_ops_permission(
                ctx, [{"op": "key.revoke", "id": "k-a"}]
            )
        )


class QuotaIdentityScopeTests(GovernanceTestBase):
    async def test_new_quota_scopes_validate_and_read_usage(self):
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS teams (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
                name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
                login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS team_memberships (
                team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
            );
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-off','t1','org-a','停用团队',NULL,NULL,0);
            INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active');
            INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-off','t1','internal',0,'disabled');
            INSERT INTO team_memberships VALUES ('tm-a','u1','admin',1);
            """
        )
        conn.commit()
        conn.close()
        kw = dict(
            registry_db=str(self.registry),
            keys_db=str(self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )
        for op in [
            {"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a"},
            {"op": "quota.upsert", "scope_kind": "user", "scope_id": "u1"},
            {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1"},
            {"op": "quota.upsert", "scope_kind": "agent", "scope_id": "agent-a"},
        ]:
            self.assertIsNone(governance.validate_v12_ops([op], **kw), f"{op} 应通过")
        cases = [
            ({"op": "quota.upsert", "scope_kind": "team", "scope_id": "nope"}, "团队不存在"),
            ({"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-off"}, "团队已停用"),
            ({"op": "quota.upsert", "scope_kind": "user", "scope_id": "nope"}, "用户不存在"),
            ({"op": "quota.upsert", "scope_kind": "user", "scope_id": "u-off"}, "用户已停用"),
            ({"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a"}, "team_id:user_id"),
            ({"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-b:u1"}, "成员关系不存在"),
            ({"op": "quota.upsert", "scope_kind": "agent", "scope_id": "nope"}, "Agent 不存在"),
            ({"op": "quota.upsert", "scope_kind": "agent", "scope_id": "agent-off"}, "Agent 已停用"),
        ]
        for op, expected in cases:
            problem = governance.validate_v12_ops([op], **kw) or ""
            self.assertIn(expected, problem, f"{op}: {problem}")

        # 新维度用量按 usage_daily 的 team/user 列聚合（team_member 按 team+user）
        usage_v5 = Path(self.tmp.name) / "usage-v5.db"
        conn = sqlite3.connect(usage_v5)
        conn.execute(
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, "
            "virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, "
            "failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, "
            "not_captured INTEGER, last_ts TEXT, user_id TEXT, team_id TEXT, agent_id TEXT)"
        )
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts, user_id, team_id, agent_id) "
            "VALUES (?, 'org-a','internal','','','k1','m1','deepseek','ep1',200,3,0,0,40,20,0,0,?, 'u1','tm-a','')",
            (today, f"{today}T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts, user_id, team_id, agent_id) "
            "VALUES (?, 'org-a','internal','','','k2','m1','deepseek','ep1',200,2,0,0,10,5,0,0,?, '','','agent-a')",
            (today, f"{today}T00:00:01Z"),
        )
        conn.commit()
        conn.close()
        for kind, scope_id in [("team", "tm-a"), ("user", "u1"), ("team_member", "tm-a:u1")]:
            usage = governance._scope_usage(str(usage_v5), str(self.admin), kind, scope_id, "month")
            self.assertEqual(usage["requests"], 3, f"{kind}/{scope_id}")
            self.assertEqual(usage["tokens"], 60, f"{kind}/{scope_id}")
        usage = governance._scope_usage(str(usage_v5), str(self.admin), "agent", "agent-a", "month")
        self.assertEqual(usage["requests"], 2, "agent/agent-a")
        self.assertEqual(usage["tokens"], 15, "agent/agent-a")

        # 层级上限约束：team ≤ org；project / team_member ≤ team；改上层时检查已有下层
        keys_conn = sqlite3.connect(self.keys)
        keys_conn.execute(
            "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, "
            "project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)"
        )
        keys_conn.execute("INSERT INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1)")
        keys_conn.execute("INSERT OR IGNORE INTO dictionary_entries VALUES ('project','p-a','t1','项目 A',1)")
        keys_conn.commit(); keys_conn.close()
        base_kw = dict(
            registry_db=str(self.registry),
            keys_db=str(self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )
        # 组织 org-a 已有 max_requests=100 / max_tokens=100000
        self.assertIn(
            "超过了上级 org org-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "max_requests": 200}],
                **base_kw,
            ) or "",
        )
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "max_requests": 100, "max_tokens": 100000}],
            **base_kw,
        ))
        reg = sqlite3.connect(self.registry)
        reg.execute(
            "INSERT INTO quota_policies (id, scope_kind, scope_id, period, max_requests, max_tokens, "
            "max_amount_micros, max_concurrency, rpm, tpm) VALUES "
            "('q-team','team','tm-a','month',50,5000,NULL,NULL,NULL,NULL)"
        )
        reg.execute(
            "INSERT INTO quota_policies (id, scope_kind, scope_id, period, max_requests, max_tokens, "
            "max_amount_micros, max_concurrency, rpm, tpm) VALUES "
            "('q-project','project','p-a','month',60,NULL,NULL,NULL,NULL,NULL)"
        )
        reg.commit(); reg.close()
        self.assertIn(
            "超过了上级 team tm-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "project", "scope_id": "p-a", "max_requests": 60}],
                **base_kw,
            ) or "",
        )
        self.assertIsNone(governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "project", "scope_id": "p-a", "max_requests": 50}],
            **base_kw,
        ))
        self.assertIn(
            "超过了上级 team tm-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "max_requests": 51}],
                **base_kw,
            ) or "",
        )
        # 降低组织上限：已有团队策略 50 超过新的 org 上限 40 → 拒绝
        self.assertIn(
            "超过了上级 org org-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "max_requests": 40}],
                **base_kw,
            ) or "",
        )
        # 降低团队上限：已有项目策略 60 超过新的 team 上限 50 → 拒绝
        self.assertIn(
            "超过了上级 team tm-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "max_requests": 45}],
                **base_kw,
            ) or "",
        )
        # 降低组织上限：中间团队没有策略时，下级项目策略仍受组织上限约束
        reg = sqlite3.connect(self.registry)
        reg.execute("DELETE FROM quota_policies WHERE scope_kind='team' AND scope_id='tm-a'")
        reg.commit(); reg.close()
        self.assertIn(
            "超过了上级 org org-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "max_requests": 40}],
                **base_kw,
            ) or "",
        )
        # 去掉项目策略后，组织直属 key 策略同样受组织上限约束
        reg = sqlite3.connect(self.registry)
        reg.execute("DELETE FROM quota_policies WHERE scope_kind='project' AND scope_id='p-a'")
        reg.execute(
            "INSERT INTO quota_policies (id, scope_kind, scope_id, period, max_requests, max_tokens, "
            "max_amount_micros, max_concurrency, rpm, tpm) VALUES "
            "('q-key','key','k1','month',70,NULL,NULL,NULL,NULL,NULL)"
        )
        reg.commit(); reg.close()
        self.assertIn(
            "超过了上级 org org-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "max_requests": 40}],
                **base_kw,
            ) or "",
        )
        # 降低团队上限：项目下 key 只有 project_id（team_id 为空）也要检查
        keys_conn = sqlite3.connect(self.keys)
        keys_conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, project_id) "
            "VALUES ('k-proj','t1','h-proj',1,'p-a')"
        )
        keys_conn.commit(); keys_conn.close()
        reg = sqlite3.connect(self.registry)
        reg.execute(
            "INSERT INTO quota_policies (id, scope_kind, scope_id, period, max_requests, max_tokens, "
            "max_amount_micros, max_concurrency, rpm, tpm) VALUES "
            "('q-key-proj','key','k-proj','month',55,NULL,NULL,NULL,NULL,NULL)"
        )
        reg.commit(); reg.close()
        self.assertIn(
            "超过了上级 team tm-a",
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "max_requests": 45}],
                **base_kw,
            ) or "",
        )
