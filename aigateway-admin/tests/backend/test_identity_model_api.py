"""keys v7 身份模型只读路由单测：/api/users、/api/teams、/api/projects（ASGI 直连 + 临时库）。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main


def _identity_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT,
            display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL,
            PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
            team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
            PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT,
            expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
        );
        """
    )
    for sql in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1,'研发部')",
        "INSERT INTO organizations VALUES ('o2','t1','external',1,'外部合作方')",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u1','t1','internal','alice','Alice',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u2','t1','internal','bob','Bob',0,'disabled')",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u3','t1','internal','carol','Carol',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_admin',1)",
        "INSERT INTO organization_memberships VALUES ('u1','o2','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u2','o1','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u3','o2','org_member',1)",
        "INSERT INTO teams VALUES ('tm1','t1','o1','团队一','team-one','研发团队',1)",
        "INSERT INTO teams VALUES ('tm2','t1','o2','团队二',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm-free','t1',NULL,'独立团队',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm1','u2','user',1)",
        "INSERT INTO team_memberships VALUES ('tm2','u1','user',1)",
        "INSERT INTO team_memberships VALUES ('tm-free','u2','user',1)",
        "INSERT INTO projects VALUES ('p1','t1','tm1','proj-one','项目一','研发项目',1)",
        "INSERT INTO projects VALUES ('p2','t1','tm2',NULL,'项目二',NULL,1)",
        "INSERT INTO agents VALUES ('a1','t1','Agent 1',1,0)",
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('k1','t1','h1',1,'p1','app1','tool1','u1','o1','tm1','p1',NULL,0)",
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('k2','t1','h2',1,NULL,'o1','tm1',NULL,NULL,1)",
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('k3','t1','h3',1,'u2','o1',NULL,NULL,NULL,0)",
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('k4','t1','h4',1,'u1','o2','tm2','p2',NULL,0)",
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('k5','t1','h5',1,NULL,'o1','tm1',NULL,NULL,0)",
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('k6','t1','h6',1,NULL,'o1',NULL,NULL,'a1',0)",
    ]:
        conn.execute(sql)
    conn.commit()
    conn.close()


def _old_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
        CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);
        CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);
        INSERT INTO organizations VALUES ('o1','t1','internal',1);
        """
    )
    conn.commit()
    conn.close()


class IdentityModelRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.keys = root / "keys.db"
        self.old = root / "old-keys.db"
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.usage = root / "usage.db"
        _identity_db(self.keys)
        _old_db(self.old)
        conn = sqlite3.connect(self.admin)
        conn.executescript(
            """
            CREATE TABLE admin_auth_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, event TEXT NOT NULL,
                actor_id TEXT, target_account_id TEXT, login_name TEXT, source_ip TEXT,
                user_agent TEXT, method TEXT, result TEXT NOT NULL, detail TEXT
            );
            INSERT INTO admin_auth_events (ts, event, actor_id, target_account_id, method, result)
            VALUES ('2026-12-20T08:00:00Z','login_success','u1','u1','password','success');
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, "
            "source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]', "
            "category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '', "
            "changes_json TEXT NOT NULL DEFAULT '[]')"
        )
        changes = [
            ("c-team", "2026-12-19T10:00:00Z", [{"op": "team.upsert", "id": "tm1"}], "创建团队"),
            ("c-member", "2026-12-19T11:00:00Z", [{"op": "team.member.upsert", "id": "u1@tm1"}], "加成员"),
            ("c-project", "2026-12-19T12:00:00Z", [{"op": "project.upsert", "id": "p1"}], "建项目"),
            ("c-user", "2026-12-19T13:00:00Z", [{"op": "user.upsert", "id": "u1"}], "建用户"),
            ("c-other", "2026-12-19T14:00:00Z", [{"op": "team.upsert", "id": "other"}], "别的"),
            ("c-org", "2026-12-19T09:00:00Z", [{"op": "org.upsert", "id": "o1"}], "建组织"),
            ("c-agent", "2026-12-19T15:00:00Z", [{"op": "agent.upsert", "id": "a1"}], "建 Agent"),
        ]
        for change_id, ts, items, reason in changes:
            conn.execute(
                "INSERT INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, changes_json) "
                "VALUES (?,?, 'root', ?, 'applied', ?, 'permission', ?)",
                (change_id, ts, reason, json.dumps(items), json.dumps(items)),
            )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_events (
                request_id TEXT, ts TEXT, user_id TEXT, team_id TEXT, project_id TEXT,
                model TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, virtual_key_id TEXT
            );
            INSERT INTO usage_events VALUES ('r-user','2026-12-20T01:00:00Z','u1',NULL,NULL,'m-alpha',200,5,2,'k1');
            INSERT INTO usage_events VALUES ('r-team','2026-12-20T02:00:00Z',NULL,'tm1',NULL,'m-alpha',200,3,1,'k1');
            INSERT INTO usage_events VALUES ('r-project','2026-12-20T03:00:00Z',NULL,NULL,'p1','m-alpha',200,4,2,'k1');
            """
        )
        conn.commit()
        conn.close()
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root",
                    "kind": "internal", "session_id": "sess-1", "must_change_password": False}
        self.patches = [
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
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

    async def test_agents_list_and_detail(self):
        response = await self.client.get("/api/agents")
        self.assertEqual(response.status_code, 200, response.text)
        agents = {row["id"]: row for row in response.json()["agents"]}
        self.assertEqual(set(agents), {"a1"})
        self.assertEqual(agents["a1"]["name"], "Agent 1")
        self.assertTrue(agents["a1"]["enabled"])
        self.assertFalse(agents["a1"]["kill_switch"])
        self.assertEqual(agents["a1"]["key_count"], 1)
        self.assertEqual(agents["a1"]["enabled_key_count"], 1)
        filtered = await self.client.get("/api/agents?q=nope")
        self.assertEqual(filtered.json()["agents"], [])

        detail = await self.client.get("/api/agents/a1")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual(body["agent"]["id"], "a1")
        self.assertIn("usage", body)
        self.assertEqual(set(body["usage"]), {"requests", "tokens", "spent_micros", "unpriced_tokens"})
        self.assertEqual({k["id"] for k in body["keys"]}, {"k6"})
        self.assertIn(
            "c-agent",
            {item.get("change_id") for item in body["timeline"] if item["source"] == "change"},
        )
        self.assertEqual((await self.client.get("/api/agents/nope")).status_code, 404)

        scoped = {"unrestricted": False, "org_id": "o1", "projects": None, "role": "org_admin"}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scoped):
            scoped_list = await self.client.get("/api/agents")
            self.assertEqual(scoped_list.status_code, 200)
            self.assertEqual(scoped_list.json()["agents"], [])
            self.assertEqual((await self.client.get("/api/agents/a1")).status_code, 404)
        with mock.patch.object(main, "KEYS_DB", str(self.old)):
            old_resp = await self.client.get("/api/agents")
            self.assertEqual(old_resp.status_code, 503)
            self.assertEqual(old_resp.json()["error"], "identity_model_not_ready")

    async def test_users_list_and_detail(self):
        response = await self.client.get("/api/users")
        self.assertEqual(response.status_code, 200, response.text)
        users = {row["id"]: row for row in response.json()["users"]}
        self.assertEqual(set(users), {"u1", "u2", "u3"})
        self.assertEqual(users["u1"]["org_ids"], ["o1", "o2"])
        self.assertEqual(users["u1"]["team_ids"], ["tm1", "tm2"])
        self.assertEqual(users["u1"]["key_count"], 2)
        self.assertEqual(users["u1"]["enabled_key_count"], 2)
        self.assertTrue(users["u1"]["enabled"])

        filtered = await self.client.get("/api/users?org=o2")
        self.assertEqual([r["id"] for r in filtered.json()["users"]], ["u1", "u3"])
        by_team = await self.client.get("/api/users?team=tm1")
        self.assertEqual([r["id"] for r in by_team.json()["users"]], ["u1", "u2"])
        disabled = await self.client.get("/api/users?status=disabled")
        self.assertEqual([r["id"] for r in disabled.json()["users"]], ["u2"])
        search = await self.client.get("/api/users?q=alice")
        self.assertEqual([r["id"] for r in search.json()["users"]], ["u1"])
        bad = await self.client.get("/api/users?status=weird")
        self.assertEqual(bad.status_code, 422)

        detail = await self.client.get("/api/users/u1")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual({m["organization_id"] for m in body["organizations"]}, {"o1", "o2"})
        self.assertEqual({m["team_id"] for m in body["teams"]}, {"tm1", "tm2"})
        self.assertEqual({k["id"] for k in body["keys"]}, {"k1", "k4"})
        for key in body["keys"]:
            self.assertNotIn("key_hash", key)
        self.assertEqual((await self.client.get("/api/users/nope")).status_code, 404)
        timeline = body["timeline"]
        self.assertIn("auth", {item["source"] for item in timeline})
        self.assertIn("usage", {item["source"] for item in timeline})
        change_ids = {item.get("change_id") for item in timeline if item["source"] == "change"}
        self.assertIn("c-member", change_ids)
        self.assertIn("c-user", change_ids)
        self.assertNotIn("c-other", change_ids)

    async def test_key_detail(self):
        response = await self.client.get("/api/keys/k1")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["key"]["id"], "k1")
        self.assertEqual(body["key"]["status"], "active")
        self.assertEqual(body["key"]["default_project_id"], "p1")
        self.assertEqual(body["key"]["default_application_id"], "app1")
        self.assertEqual(body["key"]["default_tool_id"], "tool1")
        # allowed_models 列存 JSON 文本，读接口必须还原成数组
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE virtual_keys SET allowed_models='[\"m-alpha\"]' WHERE id='k1'")
        conn.commit()
        conn.close()
        parsed = await self.client.get("/api/keys/k1")
        self.assertEqual(parsed.json()["key"]["allowed_models"], ["m-alpha"])
        listed = await self.client.get("/api/keys")
        self.assertEqual(
            next(row for row in listed.json()["keys"] if row["id"] == "k1")["allowed_models"],
            ["m-alpha"],
        )
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE virtual_keys SET allowed_models=NULL WHERE id='k1'")
        conn.commit()
        conn.close()
        self.assertTrue(body["key"]["enabled"])
        self.assertIsInstance(body["timeline"], list)
        self.assertEqual((await self.client.get("/api/keys/nope")).status_code, 404)
        scoped = {"unrestricted": False, "org_id": "o2", "projects": None, "role": "org_admin"}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scoped):
            self.assertEqual((await self.client.get("/api/keys/k1")).status_code, 404)
        with mock.patch.object(main, "KEYS_DB", str(self.old)):
            old_resp = await self.client.get("/api/keys/k1")
            self.assertEqual(old_resp.status_code, 503)
            self.assertEqual(old_resp.json()["error"], "identity_model_not_ready")

    async def test_teams_list_and_detail(self):
        response = await self.client.get("/api/teams")
        self.assertEqual(response.status_code, 200, response.text)
        teams = {row["id"]: row for row in response.json()["teams"]}
        self.assertEqual(set(teams), {"tm1", "tm2", "tm-free"})
        self.assertEqual(teams["tm1"]["member_count"], 2)
        self.assertEqual(teams["tm1"]["project_count"], 1)
        self.assertEqual(teams["tm1"]["key_count"], 3)
        self.assertIsNone(teams["tm-free"]["organization_id"])
        filtered = await self.client.get("/api/teams?org=o2")
        self.assertEqual([r["id"] for r in filtered.json()["teams"]], ["tm2"])
        search = await self.client.get("/api/teams?q=team-one")
        self.assertEqual([r["id"] for r in search.json()["teams"]], ["tm1"])

        detail = await self.client.get("/api/teams/tm1")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual({m["user_id"] for m in body["members"]}, {"u1", "u2"})
        self.assertEqual(body["members"][0]["login_name"], "alice")
        self.assertEqual([p["id"] for p in body["projects"]], ["p1"])
        self.assertEqual([k["id"] for k in body["keys"]], ["k1", "k2", "k5"])
        self.assertEqual((await self.client.get("/api/teams/nope")).status_code, 404)
        team_changes = {
            item.get("change_id") for item in body["timeline"] if item["source"] == "change"
        }
        self.assertEqual(team_changes, {"c-team", "c-member"})
        self.assertIn("usage", {item["source"] for item in body["timeline"]})

    async def test_projects_list_and_detail(self):
        response = await self.client.get("/api/projects")
        self.assertEqual(response.status_code, 200, response.text)
        projects = {row["id"]: row for row in response.json()["projects"]}
        self.assertEqual(set(projects), {"p1", "p2"})
        self.assertEqual(projects["p1"]["team_name"], "团队一")
        self.assertEqual(projects["p1"]["key_count"], 1)
        filtered = await self.client.get("/api/projects?team=tm2")
        self.assertEqual([r["id"] for r in filtered.json()["projects"]], ["p2"])
        search = await self.client.get("/api/projects?q=proj-one")
        self.assertEqual([r["id"] for r in search.json()["projects"]], ["p1"])

        detail = await self.client.get("/api/projects/p1")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual(body["project"]["team_name"], "团队一")
        self.assertEqual([k["id"] for k in body["keys"]], ["k1"])
        self.assertEqual((await self.client.get("/api/projects/nope")).status_code, 404)
        project_changes = {
            item.get("change_id") for item in body["timeline"] if item["source"] == "change"
        }
        self.assertEqual(project_changes, {"c-project"})
        self.assertIn("usage", {item["source"] for item in body["timeline"]})

    async def test_keys_ownership_fields_and_filters(self):
        response = await self.client.get("/api/keys")
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row["id"]: row for row in response.json()["keys"]}
        self.assertEqual(set(rows), {"k1", "k2", "k3", "k4", "k5", "k6"})
        for row in rows.values():
            self.assertNotIn("key_hash", row)
            self.assertIsInstance(row["is_service_account"], bool)
        self.assertEqual(rows["k1"]["user_id"], "u1")
        self.assertEqual(rows["k1"]["team_id"], "tm1")
        self.assertEqual(rows["k1"]["organization_id"], "o1")
        self.assertEqual(rows["k1"]["project_id"], "p1")
        self.assertEqual(rows["k1"]["default_project_id"], "p1")
        self.assertEqual(rows["k1"]["default_application_id"], "app1")
        self.assertEqual(rows["k1"]["default_tool_id"], "tool1")
        self.assertIsNone(rows["k2"]["default_project_id"])
        self.assertFalse(rows["k1"]["is_service_account"])
        self.assertTrue(rows["k2"]["is_service_account"])
        self.assertIsNone(rows["k2"]["user_id"])
        self.assertEqual(rows["k1"]["status"], "active")
        self.assertEqual(rows["k2"]["status"], "active")
        self.assertEqual(rows["k3"]["status"], "user_disabled")
        self.assertEqual(rows["k4"]["status"], "active")
        self.assertEqual(rows["k5"]["status"], "active")
        self.assertEqual(rows["k6"]["status"], "active")

        for query, expected in [
            ("user=u1", {"k1", "k4"}),
            ("team=tm1", {"k1", "k2", "k5"}),
            ("org=o2", {"k4"}),
            ("project=p1", {"k1"}),
            ("agent=a1", {"k6"}),
            ("service_account=true", {"k2"}),
            ("service_account=false", {"k1", "k3", "k4", "k5", "k6"}),
            ("type=personal", {"k3"}),
            ("type=team_member", {"k1", "k4"}),
            ("type=team", {"k5"}),
            ("type=service_account", {"k2"}),
            ("type=agent", {"k6"}),
        ]:
            resp = await self.client.get("/api/keys?" + query)
            self.assertEqual(resp.status_code, 200, f"{query}: {resp.text}")
            self.assertEqual({r["id"] for r in resp.json()["keys"]}, expected, query)
        self.assertEqual((await self.client.get("/api/keys?service_account=maybe")).status_code, 422)
        self.assertEqual((await self.client.get("/api/keys?type=robot")).status_code, 422)

    async def test_keys_filters_fall_back_to_team_org_and_default_project(self):
        await self._update_db(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, organization_id, project_id, default_project_id, is_service_account) "
            "VALUES ('k7','t1','h7',1,'tm1',NULL,NULL,'p1',0)"
        )
        by_org = await self.client.get("/api/keys?org=o1")
        self.assertEqual(by_org.status_code, 200, by_org.text)
        by_org_rows = {row["id"]: row for row in by_org.json()["keys"]}
        self.assertIn("k7", by_org_rows)
        self.assertEqual(by_org_rows["k7"]["org_id"], "o1")
        by_project = await self.client.get("/api/keys?project=p1")
        self.assertEqual(by_project.status_code, 200, by_project.text)
        self.assertIn("k7", {row["id"] for row in by_project.json()["keys"]})
        other_project = await self.client.get("/api/keys?project=p2")
        self.assertNotIn("k7", {row["id"] for row in other_project.json()["keys"]})
        detail = await self.client.get("/api/keys/k7")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["key"]["org_id"], "o1")

    async def _update_db(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(sql, params)
        conn.commit()
        conn.close()

    async def _status_of(self, key_id: str) -> str:
        resp = await self.client.get("/api/keys")
        self.assertEqual(resp.status_code, 200, resp.text)
        return {r["id"]: r for r in resp.json()["keys"]}[key_id]["status"]

    async def test_new_model_key_status_tracks_team_project_agent_and_org(self):
        self.assertEqual(await self._status_of("k1"), "active")

        # 停用团队 -> team_disabled
        await self._update_db("UPDATE teams SET enabled=0 WHERE id='tm2'")
        self.assertEqual(await self._status_of("k4"), "team_disabled")
        await self._update_db("UPDATE teams SET enabled=1 WHERE id='tm2'")

        # 停用项目 -> project_disabled
        await self._update_db("UPDATE projects SET enabled=0 WHERE id='p1'")
        self.assertEqual(await self._status_of("k1"), "project_disabled")
        await self._update_db("UPDATE projects SET enabled=1 WHERE id='p1'")

        # 停用/隔离 Agent -> agent_disabled
        await self._update_db("UPDATE agents SET kill_switch=1 WHERE id='a1'")
        self.assertEqual(await self._status_of("k6"), "agent_disabled")
        await self._update_db("UPDATE agents SET kill_switch=0, enabled=0 WHERE id='a1'")
        self.assertEqual(await self._status_of("k6"), "agent_disabled")
        await self._update_db("UPDATE agents SET enabled=1 WHERE id='a1'")

        # 组织成员关系停用/缺失 -> org_member_*
        await self._update_db(
            "UPDATE organization_memberships SET enabled=0 WHERE user_id='u1' AND organization_id='o1'"
        )
        self.assertEqual(await self._status_of("k1"), "org_member_disabled")
        await self._update_db(
            "UPDATE organization_memberships SET enabled=1 WHERE user_id='u1' AND organization_id='o1'"
        )

        # 团队成员关系停用 -> team_member_disabled
        await self._update_db(
            "UPDATE team_memberships SET enabled=0 WHERE team_id='tm1' AND user_id='u1'"
        )
        self.assertEqual(await self._status_of("k1"), "team_member_disabled")
        await self._update_db(
            "UPDATE team_memberships SET enabled=1 WHERE team_id='tm1' AND user_id='u1'"
        )

        # 显式组织与团队组织冲突 -> organization_team_mismatch
        await self._update_db("UPDATE virtual_keys SET organization_id='o2' WHERE id='k1'")
        self.assertEqual(await self._status_of("k1"), "organization_team_mismatch")
        await self._update_db("UPDATE virtual_keys SET organization_id='o1' WHERE id='k1'")

        # 服务账号带用户 -> service_account_invalid
        await self._update_db("UPDATE virtual_keys SET user_id='u1' WHERE id='k2'")
        self.assertEqual(await self._status_of("k2"), "service_account_invalid")
        await self._update_db("UPDATE virtual_keys SET user_id=NULL WHERE id='k2'")

        # 封禁：enabled 仍为 1 但 blocked=1 -> blocked；解除后恢复 active
        await self._update_db("UPDATE virtual_keys SET blocked=1 WHERE id='k2'")
        self.assertEqual(await self._status_of("k2"), "blocked")
        await self._update_db("UPDATE virtual_keys SET blocked=0 WHERE id='k2'")
        self.assertEqual(await self._status_of("k2"), "active")

        # 无任何归属 -> key_owner_missing
        await self._update_db(
            "UPDATE virtual_keys SET user_id=NULL, team_id=NULL, agent_id=NULL WHERE id='k6'"
        )
        self.assertEqual(await self._status_of("k6"), "key_owner_missing")

    async def test_organization_detail_aggregates_members_teams_projects_and_keys(self):
        response = await self.client.get("/api/organizations/o1")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["organization"]["id"], "o1")
        self.assertEqual(body["organization"]["name"], "研发部")
        self.assertTrue(body["organization"]["enabled"])
        self.assertEqual({m["user_id"] for m in body["members"]}, {"u1", "u2"})
        self.assertEqual(body["members"][0]["login_name"], "alice")
        self.assertEqual([t["id"] for t in body["teams"]], ["tm1"])
        self.assertEqual(body["teams"][0]["member_count"], 2)
        self.assertEqual([p["id"] for p in body["projects"]], ["p1"])
        self.assertEqual(
            {k["id"] for k in body["keys"]}, {"k1", "k2", "k3", "k5", "k6"}
        )
        self.assertIn(
            "c-org",
            {item.get("change_id") for item in body["timeline"] if item["source"] == "change"},
        )
        self.assertEqual((await self.client.get("/api/organizations/nope")).status_code, 404)

        with mock.patch.object(main, "KEYS_DB", str(self.old)):
            old_resp = await self.client.get("/api/organizations/o1")
            self.assertEqual(old_resp.status_code, 503)
            self.assertEqual(old_resp.json()["error"], "identity_model_not_ready")

        scoped = {"unrestricted": False, "org_id": "o2", "projects": None, "role": "org_admin"}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scoped):
            self.assertEqual((await self.client.get("/api/organizations/o1")).status_code, 404)

    async def test_chat_list_keys_uses_new_model_status(self):
        from server.chat import tools as chat_tools

        result = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(result["ok"], result)
        rows = {row["id"]: row for row in result["keys"]}
        self.assertEqual(rows["k1"]["status"], "active")
        self.assertEqual(rows["k1"]["default_project_id"], "p1")
        self.assertEqual(rows["k1"]["default_application_id"], "app1")
        self.assertEqual(rows["k1"]["default_tool_id"], "tool1")
        self.assertIsNone(rows["k2"]["default_application_id"])
        self.assertEqual(rows["k3"]["status"], "user_disabled")
        self.assertEqual(rows["k3"]["status_text"], "用户已停用")
        self.assertEqual(rows["k6"]["agent_id"], "a1")
        for field in ("default_project_id", "default_application_id", "default_tool_id"):
            self.assertIn(field, rows["k1"], field)
        filtered = chat_tools.tool_list_keys({"status": "user_disabled"}, self.ctx)
        self.assertEqual([row["id"] for row in filtered["keys"]], ["k3"])

    async def test_chat_identity_list_tools(self):
        from server.chat import tools as chat_tools

        users = chat_tools.tool_list_users({})
        self.assertTrue(users["ok"], users)
        by_id = {row["id"]: row for row in users["users"]}
        self.assertEqual(by_id["u1"]["org_ids"], ["o1", "o2"])
        self.assertEqual(by_id["u1"]["team_ids"], ["tm1", "tm2"])
        self.assertEqual(by_id["u1"]["key_count"], 2)
        self.assertEqual([row["id"] for row in chat_tools.tool_list_users({"org": "o1"})["users"]], ["u1", "u2"])
        self.assertEqual([row["id"] for row in chat_tools.tool_list_users({"status": "disabled"})["users"]], ["u2"])
        self.assertEqual([row["id"] for row in chat_tools.tool_list_users({"q": "carol"})["users"]], ["u3"])

        teams = chat_tools.dispatch("list_teams", {}, role="platform_admin", ctx=self.ctx)
        self.assertTrue(teams["ok"], teams)
        team = next(row for row in teams["teams"] if row["id"] == "tm1")
        self.assertEqual((team["member_count"], team["project_count"], team["key_count"]), (2, 1, 3))
        self.assertEqual(team["organization_name"], "研发部")
        self.assertNotIn("models", team)
        self.assertEqual(
            [row["id"] for row in chat_tools.dispatch("list_teams", {"org": "o1"}, role="platform_admin", ctx=self.ctx)["teams"]],
            ["tm1"],
        )

        projects = chat_tools.tool_list_projects({})
        self.assertTrue(projects["ok"], projects)
        project = next(row for row in projects["projects"] if row["id"] == "p1")
        self.assertEqual((project["team_id"], project["key_count"]), ("tm1", 1))
        self.assertEqual([row["id"] for row in chat_tools.tool_list_projects({"team": "tm2"})["projects"]], ["p2"])

        agents = chat_tools.tool_list_agents({})
        self.assertTrue(agents["ok"], agents)
        agent = agents["agents"][0]
        self.assertEqual((agent["id"], agent["key_count"], agent["enabled_key_count"]), ("a1", 1, 1))
        self.assertFalse(agent["kill_switch"])

    async def test_chat_identity_write_forms(self):
        from server.chat import write as chat_write

        # 新建用户默认值 / 已有用户回读现状
        fresh = chat_write.propose("user_upsert", {"id": "u9"})
        self.assertTrue(fresh["ok"], fresh)
        self.assertEqual(fresh["prefill"]["kind"], "internal")
        self.assertTrue(fresh["prefill"]["enabled"])
        self.assertEqual(fresh["prefill"]["status"], "active")
        existing = chat_write.propose("user_upsert", {"id": "u1"})
        self.assertTrue(existing["ok"], existing)
        self.assertEqual(existing["prefill"]["login_name"], "alice")
        self.assertEqual(existing["prefill"]["display_name"], "Alice")
        self.assertIn("status", [f["name"] for f in existing["form"]["fields"]])

        # 停用 / 启用 / 删除用户：存在回读、不存在明确拒绝
        self.assertTrue(chat_write.propose("user_disable", {"id": "u2"})["ok"])
        self.assertTrue(chat_write.propose("user_enable", {"id": "u2"})["ok"])
        self.assertTrue(chat_write.propose("user_delete", {"id": "u2"})["ok"])
        missing = chat_write.propose("user_disable", {"id": "u-missing"})
        self.assertFalse(missing["ok"])
        self.assertIn("没有这个用户", missing["error"])

        # 组织删除
        self.assertTrue(chat_write.propose("org_delete", {"id": "o1"})["ok"])
        self.assertIn("没有这个组织", chat_write.propose("org_delete", {"id": "o-missing"})["error"])

        # 组织成员关系：已有成员回读角色，新成员默认 org_member
        member = chat_write.propose("org_member_upsert", {"user_id": "u1", "organization_id": "o1"})
        self.assertTrue(member["ok"], member)
        self.assertEqual(member["prefill"]["user_role"], "org_admin")
        new_member = chat_write.propose("org_member_upsert", {"user_id": "u2", "organization_id": "o2"}) 
        self.assertEqual(new_member["prefill"]["user_role"], "org_member")
        self.assertTrue(new_member["prefill"]["enabled"])
        self.assertFalse(chat_write.propose("org_member_upsert", {"user_id": "u1"})["ok"])
        removed = chat_write.propose("org_member_remove", {"user_id": "u1", "organization_id": "o1"})
        self.assertTrue(removed["ok"], removed)
        self.assertEqual(removed["prefill"]["user_role"], "org_admin")
        self.assertIn("不在该组织", chat_write.propose("org_member_remove", {"user_id": "u2", "organization_id": "o2"})["error"])

        # 团队：已有回读（本夹具旧库没有 models 列也照常）、新建默认值
        team = chat_write.propose("team_upsert", {"id": "tm1"})
        self.assertTrue(team["ok"], team)
        self.assertEqual(team["prefill"]["name"], "团队一")
        self.assertEqual(team["prefill"]["organization_id"], "o1")
        self.assertEqual(team["prefill"]["models"], "")
        self.assertEqual(team["prefill"]["models_supported"], "0")
        new_team = chat_write.propose("team_upsert", {"id": "tm-new", "organization_id": "o1"})
        self.assertTrue(new_team["ok"], new_team)
        self.assertEqual(new_team["prefill"]["organization_id"], "o1")
        self.assertTrue(new_team["prefill"]["enabled"])
        self.assertTrue(chat_write.propose("team_disable", {"id": "tm1"})["ok"])
        self.assertTrue(chat_write.propose("team_enable", {"id": "tm1"})["ok"])
        self.assertTrue(chat_write.propose("team_delete", {"id": "tm1"})["ok"])

        # 团队成员
        tm_new = chat_write.propose("team_member_upsert", {"team_id": "tm1", "user_id": "u1"})
        self.assertEqual(tm_new["prefill"]["role"], "admin")
        tm_other = chat_write.propose("team_member_upsert", {"team_id": "tm2", "user_id": "u3"})
        self.assertTrue(tm_other["ok"], tm_other)
        self.assertTrue(tm_other["prefill"]["enabled"])
        self.assertTrue(chat_write.propose("team_member_remove", {"team_id": "tm1", "user_id": "u1"})["ok"])
        self.assertIn("不在该团队", chat_write.propose("team_member_remove", {"team_id": "tm2", "user_id": "u3"})["error"])

        # 项目
        project = chat_write.propose("project_upsert", {"id": "p1"})
        self.assertTrue(project["ok"], project)
        self.assertEqual(project["prefill"]["team_id"], "tm1")
        self.assertEqual(project["prefill"]["name"], "项目一")
        no_team = chat_write.propose("project_upsert", {"id": "p-new"})
        self.assertFalse(no_team["ok"])
        self.assertIn("所属团队", no_team["error"])
        new_project = chat_write.propose("project_upsert", {"id": "p-new", "team_id": "tm1", "name": "新项目"})
        self.assertTrue(new_project["ok"], new_project)
        self.assertEqual(new_project["prefill"]["team_id"], "tm1")
        self.assertTrue(chat_write.propose("project_disable", {"id": "p1"})["ok"])
        self.assertTrue(chat_write.propose("project_delete", {"id": "p1"})["ok"])

        # Agent
        agent = chat_write.propose("agent_upsert", {"id": "a1"})
        self.assertTrue(agent["ok"], agent)
        self.assertEqual(agent["prefill"]["name"], "Agent 1")
        self.assertTrue(agent["prefill"]["enabled"])
        self.assertFalse(agent["prefill"]["kill_switch"])
        new_agent = chat_write.propose("agent_upsert", {"id": "a-new"})
        self.assertTrue(new_agent["prefill"]["enabled"])
        self.assertTrue(chat_write.propose("agent_disable", {"id": "a1"})["ok"])
        self.assertTrue(chat_write.propose("agent_enable", {"id": "a1"})["ok"])

        # 密钥后缀操作：备注 / 封禁 / 解封 / 删除；别名在缺列的老库上明确拒绝
        note = chat_write.propose("key_set_note", {"id": "k1"})
        self.assertTrue(note["ok"], note)
        self.assertEqual(note["prefill"]["key_prefix"], "")
        block = chat_write.propose("key_block", {"id": "k1"})
        self.assertTrue(block["ok"], block)
        self.assertFalse(block["prefill"]["blocked"])
        self.assertTrue(chat_write.propose("key_unblock", {"id": "k1"})["ok"])
        self.assertTrue(chat_write.propose("key_delete", {"id": "k1"})["ok"])
        self.assertIn("没有这把密钥", chat_write.propose("key_delete", {"id": "k-missing"})["error"])
        alias = chat_write.propose("key_set_alias", {"id": "k1"})
        self.assertFalse(alias["ok"])
        self.assertIn("密钥别名列", alias["error"])

        # 表单字段校验：枚举与必填由服务端校验拦住
        errors = chat_write.validate_values("user_upsert", {"id": "u1", "kind": "bogus", "status": "bogus"})
        self.assertTrue(any("类型" in item for item in errors), errors)
        self.assertTrue(any("状态" in item for item in errors), errors)
        self.assertIn("必填", " ".join(chat_write.validate_values("org_member_upsert", {"user_id": "u1"})))
        bad_role = chat_write.validate_values("team_member_upsert", {"team_id": "tm1", "user_id": "u1", "role": "owner"})
        self.assertTrue(any("团队角色" in item for item in bad_role), bad_role)

        # 新库列存在时：models 标记支持并回显名单，密钥别名可写
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "ALTER TABLE teams ADD COLUMN models TEXT;"
            "ALTER TABLE projects ADD COLUMN models TEXT;"
            "ALTER TABLE virtual_keys ADD COLUMN key_alias TEXT;"
        )
        conn.execute("UPDATE teams SET models = '[\"deepseek-flash\", \"deepseek-v4-pro\"]' WHERE id = 'tm1'")
        conn.commit()
        conn.close()
        team_models = chat_write.propose("team_upsert", {"id": "tm1"})
        self.assertTrue(team_models["ok"], team_models)
        self.assertEqual(team_models["prefill"]["models_supported"], "1")
        self.assertEqual(team_models["prefill"]["models"], "deepseek-flash, deepseek-v4-pro")
        new_project_models = chat_write.propose("project_upsert", {"id": "p-new", "team_id": "tm1", "models": "deepseek-flash"})
        self.assertTrue(new_project_models["ok"], new_project_models)
        self.assertEqual(new_project_models["prefill"]["models_supported"], "1")
        self.assertEqual(new_project_models["prefill"]["models"], "deepseek-flash")
        alias_ok = chat_write.propose("key_set_alias", {"id": "k1"})
        self.assertTrue(alias_ok["ok"], alias_ok)
        self.assertIn("key_alias", [field["name"] for field in alias_ok["form"]["fields"]])

        # 权限动作与工具声明一一对应（新增 24 个写表单）
        from server.auth import permissions as perm

        for kind, action in [
            ("user_upsert", "user.write"),
            ("org_member_upsert", "team.write"),
            ("team_upsert", "team.write"),
            ("project_upsert", "project.write"),
            ("agent_upsert", "identity.write"),
            ("key_block", "key.write"),
            ("org_delete", "identity.write"),
        ]:
            self.assertEqual(perm.WRITE_KIND_ACTIONS[kind], action, kind)
            self.assertIn("propose_" + kind, chat_write.handlers())

    async def test_scope_filters_org_bound_reads(self):
        scoped = {"unrestricted": False, "org_id": "o1", "projects": None, "role": "org_admin"}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scoped):
            users = await self.client.get("/api/users")
            self.assertEqual({r["id"] for r in users.json()["users"]}, {"u1", "u2"})
            teams = await self.client.get("/api/teams")
            self.assertEqual({r["id"] for r in teams.json()["teams"]}, {"tm1"})
            projects = await self.client.get("/api/projects")
            self.assertEqual({r["id"] for r in projects.json()["projects"]}, {"p1"})
            keys = await self.client.get("/api/keys")
            self.assertEqual(
                {r["id"] for r in keys.json()["keys"]}, {"k1", "k2", "k3", "k5", "k6"}
            )
            self.assertEqual((await self.client.get("/api/teams/tm2")).status_code, 404)
            self.assertEqual((await self.client.get("/api/projects/p2")).status_code, 404)
            self.assertEqual((await self.client.get("/api/users/u3")).status_code, 404)

    async def test_old_or_missing_keys_db_fails_closed(self):
        with mock.patch.object(main, "KEYS_DB", str(self.old)):
            for path in ("/api/users", "/api/teams", "/api/projects", "/api/agents"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 503, path)
                body = response.json()
                self.assertEqual(body["error"], "identity_model_not_ready", path)
                self.assertIn("admin migrate --keys", body["detail"])
        with mock.patch.object(main, "KEYS_DB", ""):
            response = await self.client.get("/api/users")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"], "keys_store_not_configured")


if __name__ == "__main__":
    unittest.main()
