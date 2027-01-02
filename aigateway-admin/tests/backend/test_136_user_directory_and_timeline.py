"""#136 内部用户目录与用户详情：只读接口、失败关闭、角色范围与时间线裁剪。

测试方案：docs/test/136-内部用户目录与详情.md
本文件只放测试、测试夹具(Mock)与断言，不改实现；身份库、管理库、登记库与用量库都用临时 SQLite，
时间戳相对当前 UTC 时间生成（不写死绝对日期）。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import server.main as main
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-136-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-136-"
NOTE_SENTINEL = "SENTINEL-NOTE-136-"
PASSWORD_DETAIL_SENTINEL = "SENTINEL-PASSWORD-DETAIL-136"


class UserDirectoryBase(PortalTestBase):
    """在 PortalTestBase 临时库上铺一套固定的身份/用量/审计夹具。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc)
        self._seed_identity_world()
        self._ensure_usage_table()
        self._ensure_changes_table()

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _seed_identity_world(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            DELETE FROM team_memberships;
            DELETE FROM virtual_keys;
            DELETE FROM projects;
            DELETE FROM teams;
            DELETE FROM organization_memberships;
            DELETE FROM users;
            """
        )
        users = [
            ("u-a1", "t1", "internal", "alice", "Alice Zhang", 1, "active"),
            ("u-a2", "t1", "internal", "bob", "Bob Li", 0, "disabled"),
            ("u-inv", "t1", "internal", "carol", "Carol", 1, "invited"),
            ("u-b1", "t1", "external", "dave", "Dave", 1, "active"),
            ("u-both", "t1", "internal", "erin", "Erin", 1, "active"),
            ("u-disabled-mem", "t1", "internal", "frank", "Frank", 1, "active"),
            ("u-zero", "t1", "internal", "grace", "Grace", 1, "active"),
        ]
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES (?,?,?,?,?,?,?)",
            users,
        )
        memberships = [
            ("u-a1", "org-a", "org_member", 1),
            ("u-a2", "org-a", "org_member", 1),
            ("u-inv", "org-a", "org_member", 1),
            ("u-b1", "org-b", "org_member", 1),
            ("u-both", "org-a", "org_admin", 1),
            ("u-both", "org-b", "org_member", 1),
            ("u-disabled-mem", "org-a", "org_member", 0),
            ("u-disabled-mem", "org-b", "org_member", 1),
        ]
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            memberships,
        )
        teams = [
            ("tm-a", "t1", "org-a", "团队 A", 1),
            ("tm-b", "t1", "org-b", "团队 B", 1),
            ("tm-scoped", "t1", "org-a", "范围团队", 1),
        ]
        conn.executemany("INSERT INTO teams (id, tenant_id, organization_id, name, enabled) VALUES (?,?,?,?,?)", teams)
        projects = [
            ("p-a", "t1", "tm-a", "项目 A", 1),
            ("p-b", "t1", "tm-b", "项目 B", 1),
            ("p-a2", "t1", "tm-a", "项目 A2", 1),
            ("p-scoped", "t1", "tm-scoped", "范围项目", 1),
        ]
        conn.executemany(
            "INSERT INTO projects (id, tenant_id, team_id, name, enabled) VALUES (?,?,?,?,?)", projects
        )
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "u-a1", "user", 1),
                ("tm-a", "u-both", "admin", 1),
                ("tm-b", "u-both", "user", 1),
            ],
        )
        keys = [
            ("k-a1", "t1", HASH_SENTINEL + "KA1", 1, PREFIX_SENTINEL + "KA1", NOTE_SENTINEL + "KA1",
             "u-a1", "org-a", "tm-a", "p-a", None, 0),
            ("k-a2", "t1", HASH_SENTINEL + "KA2", 0, PREFIX_SENTINEL + "KA2", NOTE_SENTINEL + "KA2",
             "u-a1", "org-a", "tm-a", "p-a", None, 0),
            ("k-both-a", "t1", HASH_SENTINEL + "KBOTHA", 1, PREFIX_SENTINEL + "KBOTHA", NOTE_SENTINEL + "KBOTHA",
             "u-both", "org-a", "tm-a", "p-a", None, 0),
            ("k-b1", "t1", HASH_SENTINEL + "KB1", 1, PREFIX_SENTINEL + "KB1", NOTE_SENTINEL + "KB1",
             "u-b1", "org-b", "tm-b", "p-b", None, 0),
            ("k-nouser", "t1", HASH_SENTINEL + "KNOUSER", 1, PREFIX_SENTINEL + "KNOUSER", NOTE_SENTINEL + "KNOUSER",
             None, "org-a", "tm-a", "p-a", None, 0),
        ]
        conn.executemany(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, note, "
            "user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            keys,
        )
        conn.commit()
        conn.close()

    def _ensure_usage_table(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.execute("DROP TABLE IF EXISTS usage_events")
        conn.execute(
            "CREATE TABLE usage_events ("
            "request_id TEXT, ts TEXT, user_id TEXT, org_id TEXT, team_id TEXT, project_id TEXT, "
            "model TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, virtual_key_id TEXT)"
        )
        conn.commit()
        conn.close()

    def _ensure_changes_table(self) -> None:
        conn = sqlite3.connect(self.registry)
        conn.execute("DROP TABLE IF EXISTS admin_changes")
        conn.execute(
            "CREATE TABLE admin_changes ("
            "change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT NOT NULL DEFAULT '', "
            "reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]', "
            "category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '', "
            "changes_json TEXT NOT NULL DEFAULT '[]')"
        )
        conn.commit()
        conn.close()

    def _iso(self, seconds_ago: int) -> str:
        return (self.now - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _insert_usage(
        self,
        request_id: str,
        ts: str,
        user_id: str = "u-a1",
        org_id: str | None = "org-a",
        project_id: str | None = "p-a",
        *,
        model: str = "m-alpha",
        status_code: int = 200,
        tokens_in: int = 5,
        tokens_out: int = 2,
        virtual_key_id: str = "k-a1",
        team_id: str | None = "tm-a",
        db_path: Path | None = None,
    ) -> None:
        conn = sqlite3.connect(db_path or self.usage)
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, user_id, org_id, team_id, project_id, "
            "model, status_code, tokens_in, tokens_out, virtual_key_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (request_id, ts, user_id, org_id, team_id, project_id, model, status_code,
             tokens_in, tokens_out, virtual_key_id),
        )
        conn.commit()
        conn.close()

    def _insert_change(
        self,
        change_id: str,
        ts: str,
        scope: str | None,
        targets: list[str],
        *,
        db_path: Path | None = None,
        actor: str = "root",
        reason: str = "测试变更",
        category: str = "permission",
    ) -> None:
        items = [{"op": "user.upsert" if target.startswith("u-") else "team.upsert", "id": target} for target in targets]
        conn = sqlite3.connect(db_path or self.registry)
        conn.execute(
            "INSERT INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, scope, changes_json) "
            "VALUES (?,?,?,?,'applied',?,?,?,?)",
            (change_id, ts, actor, reason, json.dumps(items, ensure_ascii=False), category, scope,
             json.dumps(items, ensure_ascii=False)),
        )
        conn.commit()
        conn.close()

    def _insert_auth(
        self,
        ts: str,
        event: str,
        actor_id: str | None,
        target_account_id: str | None,
        *,
        result: str = "success",
        method: str = "password",
        detail: str | None = None,
    ) -> None:
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO admin_auth_events (ts, event, actor_id, target_account_id, method, result, detail) "
            "VALUES (?,?,?,?,?,?,?)",
            (ts, event, actor_id, target_account_id, method, result, detail),
        )
        conn.commit()
        conn.close()

    def _new_external_account(self, login_name: str) -> str:
        account, invite = self.store.create_account(login_name, "external", login_name, created_by=self.root_id)
        self.store.accept_invite(invite["token"], PASSWORD)
        return account["id"]

    def _new_internal_account(self, login_name: str, role: str | None) -> str:
        account, invite = self.store.create_account(login_name, "internal", login_name, created_by=self.root_id)
        self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

    def _add_team_membership(self, team_id: str, user_id: str, role: str = "user", enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            (team_id, user_id, role, enabled),
        )
        conn.commit()
        conn.close()

    def _db_snapshot(self, path: Path) -> dict[str, list[tuple]]:
        conn = sqlite3.connect(path)
        try:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            return {
                table: conn.execute('SELECT * FROM "' + table + '" ORDER BY 1').fetchall()
                for table in sorted(tables)
            }
        finally:
            conn.close()

    @staticmethod
    def _assert_no_secret_sentinels(test: unittest.TestCase, text: str) -> None:
        for sentinel in (
            HASH_SENTINEL,
            PREFIX_SENTINEL,
            NOTE_SENTINEL,
            PASSWORD_DETAIL_SENTINEL,
            "key_hash",
            "key_prefix",
        ):
            test.assertNotIn(sentinel, text, "响应不得包含密钥敏感字段或哨兵：" + sentinel)

    @staticmethod
    def _sources(timeline: list[dict]) -> list[str]:
        return [item["source"] for item in timeline]

    @staticmethod
    def _assert_desc(test: unittest.TestCase, timeline: list[dict]) -> None:
        timestamps = [str(item.get("ts") or "") for item in timeline]
        test.assertEqual(timestamps, sorted(timestamps, reverse=True), "时间线必须按时间倒序")


class UserDirectoryAndDetailApiTests(UserDirectoryBase):
    # ── AC-1 ────────────────────────────────────────────────────────────────

    async def test_ac1_directory_filters_counts_and_invalid_status(self) -> None:
        self.use_account(self.root_id, "internal")
        response = await self.client.get("/api/users")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        by_id = {row["id"]: row for row in body["users"]}
        self.assertEqual(
            set(by_id),
            {"u-a1", "u-a2", "u-inv", "u-b1", "u-both", "u-disabled-mem", "u-zero"},
        )
        alice = by_id["u-a1"]
        self.assertEqual(alice["login_name"], "alice")
        self.assertEqual(alice["display_name"], "Alice Zhang")
        self.assertEqual(alice["org_ids"], ["org-a"])
        self.assertEqual(alice["team_ids"], ["tm-a"])
        self.assertTrue(alice["enabled"])
        self.assertEqual(alice["status"], "active")
        # 密钥计数：合计含已吊销/停用（enabled=0），启用中只数 enabled=1；无主密钥不计入用户
        self.assertEqual(alice["key_count"], 2)
        self.assertEqual(alice["enabled_key_count"], 1)
        self.assertEqual(by_id["u-both"]["key_count"], 1)
        self.assertEqual(by_id["u-both"]["enabled_key_count"], 1)
        self.assertEqual(by_id["u-a2"]["key_count"], 0)
        self._assert_no_secret_sentinels(self, response.text)

        # 关键词：编号 / 登录名 / 展示名，大小写不敏感
        for query, expected in [
            ("q=alice", ["u-a1"]),
            ("q=ALICE", ["u-a1"]),
            ("q=zhang", ["u-a1"]),
            ("q=u-b1", ["u-b1"]),
            ("q=Dave", ["u-b1"]),
            ("q=erin", ["u-both"]),
        ]:
            resp = await self.client.get("/api/users?" + query)
            self.assertEqual(resp.status_code, 200, (query, resp.text))
            self.assertEqual([r["id"] for r in resp.json()["users"]], expected, query)

        # 状态筛选
        for query, expected in [
            ("status=active", ["u-a1", "u-b1", "u-both", "u-disabled-mem", "u-zero"]),
            ("status=disabled", ["u-a2"]),
            ("status=invited", ["u-inv"]),
        ]:
            resp = await self.client.get("/api/users?" + query)
            self.assertEqual(resp.status_code, 200, (query, resp.text))
            self.assertEqual([r["id"] for r in resp.json()["users"]], expected, query)

        # 组合筛选：组织 / 团队 / 状态 / 关键词
        combined = await self.client.get("/api/users?org=org-a&team=tm-a&status=active")
        self.assertEqual(combined.status_code, 200, combined.text)
        self.assertEqual([r["id"] for r in combined.json()["users"]], ["u-a1", "u-both"])
        combined_status = await self.client.get("/api/users?org=org-a&status=disabled")
        self.assertEqual([r["id"] for r in combined_status.json()["users"]], ["u-a2"])
        combined_q = await self.client.get("/api/users?org=org-a&q=carol")
        self.assertEqual([r["id"] for r in combined_q.json()["users"]], ["u-inv"])

        # 清空筛选回到全部可见用户
        cleared = await self.client.get("/api/users")
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual({r["id"] for r in cleared.json()["users"]}, set(by_id))

        # 非法状态：可读拒绝并列出允许值，不返回空列表
        bad = await self.client.get("/api/users?status=weird")
        self.assertEqual(bad.status_code, 422, bad.text)
        bad_body = bad.json()
        self.assertEqual(bad_body.get("error"), "invalid_parameters")
        detail = str(bad_body.get("detail") or "")
        for allowed in ("invited", "active", "disabled"):
            self.assertIn(allowed, detail)
        self.assertNotIn("users", bad_body)

    # ── AC-2 ────────────────────────────────────────────────────────────────

    async def test_ac2_detail_relations_masked_keys_and_not_found(self) -> None:
        self.use_account(self.root_id, "internal")
        self._insert_change("c-136-user", self._iso(300), "org-a", ["u-a1"])
        self._insert_auth(self._iso(200), "login_success", "u-a1", "u-a1", detail=PASSWORD_DETAIL_SENTINEL)
        self._insert_usage("req-136-detail", self._iso(100), "u-a1", "org-a", "p-a")

        response = await self.client.get("/api/users/u-a1")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        user = body["user"]
        self.assertEqual(user["id"], "u-a1")
        self.assertEqual(user["login_name"], "alice")
        self.assertEqual(user["display_name"], "Alice Zhang")
        self.assertEqual(user["kind"], "internal")
        self.assertEqual(user["status"], "active")
        self.assertTrue(user["enabled"])
        self.assertEqual(user["key_count"], 2)
        self.assertEqual(user["enabled_key_count"], 1)

        organizations = {item["organization_id"]: item for item in body["organizations"]}
        self.assertEqual(
            organizations["org-a"],
            {
                "user_id": "u-a1",
                "organization_id": "org-a",
                "user_role": "org_member",
                "enabled": True,
                "organization_name": "研发",
            },
        )
        teams = {item["team_id"]: item for item in body["teams"]}
        self.assertEqual(
            teams["tm-a"],
            {
                "team_id": "tm-a",
                "user_id": "u-a1",
                "role": "user",
                "enabled": True,
                "team_name": "团队 A",
            },
        )

        # 脱敏密钥：只有编号/归属/启用状态，无哈希、无前缀、无备注、无明文
        keys = {item["id"]: item for item in body["keys"]}
        self.assertEqual(set(keys), {"k-a1", "k-a2"})
        for item in keys.values():
            self.assertEqual(
                set(item),
                {"id", "subject_id", "enabled", "organization_id", "team_id",
                 "project_id", "agent_id", "is_service_account", "status"},
            )
            self.assertIsInstance(item["enabled"], bool)
            self.assertIsInstance(item["is_service_account"], bool)
            self.assertEqual(item["status"], "active" if item["enabled"] else "revoked")
        self.assertTrue(keys["k-a1"]["enabled"])
        self.assertFalse(keys["k-a2"]["enabled"])
        self.assertEqual(keys["k-a1"]["organization_id"], "org-a")
        self.assertEqual(keys["k-a1"]["team_id"], "tm-a")
        self.assertEqual(keys["k-a1"]["project_id"], "p-a")
        self._assert_no_secret_sentinels(self, response.text)

        # 时间线：三类来源、倒序、仅既有字段
        timeline = body["timeline"]
        self.assertEqual(self._sources(timeline), ["usage", "auth", "change"])
        self._assert_desc(self, timeline)
        expected_fields = {
            "usage": {"source", "ts", "request_id", "model", "status_code", "tokens_in", "tokens_out", "virtual_key_id"},
            "auth": {"source", "ts", "event", "actor_id", "result", "method"},
            "change": {"source", "ts", "change_id", "category", "actor", "reason", "result", "ops"},
        }
        for item in timeline:
            self.assertEqual(set(item), expected_fields[item["source"]], item)
        self.assertNotIn(PASSWORD_DETAIL_SENTINEL, response.text)

        # 不存在的用户：明确 404 未找到，不伪造空白详情
        missing = await self.client.get("/api/users/ghost-136")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json(), {"error": "user_not_found"})

    # ── AC-3：角色可见范围与跨组织 ─────────────────────────────────────────

    async def test_ac3_role_visibility_cross_org_and_no_read_denied(self) -> None:
        full_ids = {"u-a1", "u-a2", "u-inv", "u-b1", "u-both", "u-disabled-mem", "u-zero"}
        org_a_ids = {"u-a1", "u-a2", "u-inv", "u-both", "u-disabled-mem"}
        org_b_ids = {"u-b1", "u-both", "u-disabled-mem"}

        # 平台超管 / 运维 / 内部只读 / 成本管理员：不受组织范围限制，看全量
        ops_id = self._new_internal_account("ops136", "ops")
        readonly_id = self._new_internal_account("readonly136", "internal_readonly")
        cost_id = self._new_internal_account("cost136", "cost_admin")
        for account_id, kind in (
            (self.root_id, "internal"),
            (ops_id, "internal"),
            (readonly_id, "internal"),
            (cost_id, "internal"),
        ):
            self.use_account(account_id, kind)
            listing = await self.client.get("/api/users")
            self.assertEqual(listing.status_code, 200, (account_id, listing.text))
            self.assertEqual({row["id"] for row in listing.json()["users"]}, full_ids)
            self.assertEqual((await self.client.get("/api/users/u-a1")).status_code, 200)
            self.assertEqual((await self.client.get("/api/users/u-b1")).status_code, 200)

        # 绑定组织管理员：只返回绑定组织可见用户；跨组织与不存在同为 404 且响应一致
        admin_a = self._new_external_account("org-admin-a")
        self.add_membership(admin_a, "org-a", "org_admin")
        self.use_account(admin_a, "external")
        scoped = await self.client.get("/api/users")
        self.assertEqual(scoped.status_code, 200, scoped.text)
        self.assertEqual({row["id"] for row in scoped.json()["users"]}, org_a_ids)
        self.assertEqual((await self.client.get("/api/users/u-a1")).status_code, 200)
        # 多组织用户在绑定组织管理员列表里可见
        self.assertIn("u-both", {row["id"] for row in scoped.json()["users"]})
        cross = await self.client.get("/api/users/u-b1")
        missing = await self.client.get("/api/users/ghost-136")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(cross.json(), missing.json(), "跨组织用户与不存在用户必须返回同一响应，不泄露存在性")
        self.assertEqual(cross.json(), {"error": "user_not_found"})
        self.assertNotIn("u-b1", cross.text)

        # 绑定组织成员（org_member）与 internal_member：同样只按绑定组织可见
        member_a = self._new_external_account("org-member-a")
        self.add_membership(member_a, "org-a", "org_member")
        internal_member = self._new_internal_account("int-member-a", "internal_member")
        self.add_membership(internal_member, "org-a", "org_member")
        for account_id, kind in ((member_a, "external"), (internal_member, "internal")):
            self.use_account(account_id, kind)
            scoped = await self.client.get("/api/users")
            self.assertEqual(scoped.status_code, 200, (account_id, scoped.text))
            self.assertEqual({row["id"] for row in scoped.json()["users"]}, org_a_ids)
            self.assertEqual((await self.client.get("/api/users/u-a1")).status_code, 200)
            cross = await self.client.get("/api/users/u-b1")
            self.assertEqual(cross.status_code, 404, cross.text)
            self.assertEqual(cross.json(), {"error": "user_not_found"})

        # 绑定 org-b 的管理员：只看到 org-b 的用户，多组织用户同样可见
        admin_b = self._new_external_account("org-admin-b")
        self.add_membership(admin_b, "org-b", "org_admin")
        self.use_account(admin_b, "external")
        scoped_b = await self.client.get("/api/users")
        self.assertEqual(scoped_b.status_code, 200, scoped_b.text)
        self.assertEqual({row["id"] for row in scoped_b.json()["users"]}, org_b_ids)
        self.assertIn("u-both", {row["id"] for row in scoped_b.json()["users"]})
        self.assertEqual((await self.client.get("/api/users/u-b1")).status_code, 200)
        self.assertEqual((await self.client.get("/api/users/u-both")).status_code, 200)
        self.assertEqual((await self.client.get("/api/users/u-a1")).status_code, 404)

        # 无用户读取权限：no_role 与 machine 均被拒且响应无数据
        no_role = self._new_internal_account("no-role-136", None)
        machine = self._new_internal_account("machine-136", "machine")
        for account_id, kind, reason in (
            (no_role, "internal", "no_role"),
            (machine, "internal", "machine_token_disabled"),
        ):
            self.use_account(account_id, kind)
            for path in ("/api/users", "/api/users/u-a1"):
                denied = await self.client.get(path)
                self.assertEqual(denied.status_code, 403, (account_id, path, denied.text))
                body = denied.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "user.read")
                self.assertEqual(body["reason"], reason)
                self.assertNotIn("users", body)
                self.assertNotIn("user", body)
                self.assertNotIn("u-a1", denied.text)

    async def test_ac3_write_endpoints_reject_without_user_write_zero_change(self) -> None:
        org_admin = self._new_external_account("write-org-admin")
        self.add_membership(org_admin, "org-a", "org_admin")
        org_member = self._new_external_account("write-org-member")
        self.add_membership(org_member, "org-a", "org_member")
        internal_member = self._new_internal_account("write-int-member", "internal_member")
        self.add_membership(internal_member, "org-a", "org_member")
        ops_id = self._new_internal_account("write-ops", "ops")
        readonly_id = self._new_internal_account("write-readonly", "internal_readonly")
        cost_id = self._new_internal_account("write-cost", "cost_admin")

        ops_doc = [{"op": "user.disable", "id": "u-a1"}]
        before = self._db_snapshot(self.keys)
        for account_id, kind in (
            (org_admin, "external"),
            (org_member, "external"),
            (internal_member, "internal"),
            (ops_id, "internal"),
            (readonly_id, "internal"),
            (cost_id, "internal"),
        ):
            self.use_account(account_id, kind)
            planned = await self.client.post("/api/change/plan", json={"ops": ops_doc})
            self.assertEqual(planned.status_code, 403, (account_id, planned.text))
            plan_body = planned.json()
            self.assertEqual(plan_body["error"], "forbidden", account_id)
            self.assertEqual(plan_body["action"], "user.write", account_id)

            token = "tok-136-" + account_id
            main._plans[token] = {
                "doc": {"ops": ops_doc},
                "used": False,
                "expires_at": time.time() + 300,
                "created_at": time.time(),
            }
            try:
                applied = await self.client.post("/api/change/apply", json={"change_token": token})
            finally:
                main._plans.pop(token, None)
            self.assertEqual(applied.status_code, 403, (account_id, applied.text))
            apply_body = applied.json()
            self.assertEqual(apply_body["error"], "forbidden", account_id)
            self.assertEqual(apply_body["action"], "user.write", account_id)

        self.assertEqual(self._db_snapshot(self.keys), before, "无写权限的直接写请求不得改动身份库")
        # 确认被尝试停用的用户仍为启用状态
        conn = sqlite3.connect(self.keys)
        status = conn.execute("SELECT status, enabled FROM users WHERE id='u-a1'").fetchone()
        conn.close()
        self.assertEqual(tuple(status), ("active", 1))

    # ── AC-4：对话目录与页面一致、角色拒绝 ──────────────────────────────────

    async def test_ac4_chat_list_users_matches_page_and_role_denied(self) -> None:
        self.use_account(self.root_id, "internal")
        cases = [
            {},
            {"q": "alice"},
            {"q": "u-b1"},
            {"q": "Dave"},
            {"status": "disabled"},
            {"status": "invited"},
            {"org": "org-a"},
            {"org": "org-a", "status": "active"},
            {"team": "tm-a"},
            {"q": "er", "org": "org-b"},
        ]
        for params in cases:
            page = await self.client.get("/api/users?" + urlencode(params))
            self.assertEqual(page.status_code, 200, (params, page.text))
            page_users = page.json()["users"]
            chat = chat_tools.tool_list_users(params)
            self.assertTrue(chat["ok"], (params, chat))
            self.assertEqual(set(chat), {"ok", "users", "total"}, params)
            self.assertEqual(chat["total"], len(chat["users"]), params)
            self.assertEqual([row["id"] for row in chat["users"]], [row["id"] for row in page_users], params)
            for chat_row, page_row in zip(chat["users"], page_users):
                for field in (
                    "id", "login_name", "display_name", "kind", "enabled", "status",
                    "org_ids", "team_ids", "key_count", "enabled_key_count",
                ):
                    self.assertEqual(chat_row[field], page_row[field], (params, chat_row["id"], field))
            self._assert_no_secret_sentinels(self, json.dumps(chat, ensure_ascii=False))

        # 非法状态两线同样拒绝并给允许值
        bad_page = await self.client.get("/api/users?status=weird")
        bad_chat = chat_tools.tool_list_users({"status": "weird"})
        self.assertEqual(bad_page.status_code, 422)
        self.assertFalse(bad_chat["ok"])
        for allowed in ("invited", "active", "disabled"):
            self.assertIn(allowed, bad_chat["error"])

        # 无 chat.use / 无 user.read 的账号：对话被拒且无数据
        org_admin = self._new_external_account("chat-org-admin")
        self.add_membership(org_admin, "org-a", "org_admin")
        internal_member = self._new_internal_account("chat-int-member", "internal_member")
        self.add_membership(internal_member, "org-a", "org_member")
        no_role = self._new_internal_account("chat-no-role", None)
        machine = self._new_internal_account("chat-machine", "machine")

        for role in ("org_admin", "org_member", "internal_member", "machine"):
            denied = chat_routes.run_tool("list_users", {}, role=role)
            self.assertFalse(denied["ok"], (role, denied))
            self.assertIn("权限", denied["error"], (role, denied))
            self.assertFalse(denied.get("users"))

        for account_id, kind in (
            (org_admin, "external"),
            (internal_member, "internal"),
            (no_role, "internal"),
            (machine, "internal"),
        ):
            self.use_account(account_id, kind)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, (account_id, info.text))
            body = info.json()
            self.assertEqual(body["error"], "forbidden")
            self.assertEqual(body["action"], "chat.use")
            self.assertNotIn("list_users", info.text)
            self.assertNotIn("alice", info.text)

    # ── AC-4：身份库不可用三类失败关闭 ──────────────────────────────────────

    async def _assert_closed(self, label: str, keys_db: str, expected_error: str, expected_status: int) -> None:
        self.use_account(self.root_id, "internal")
        with mock.patch.object(main, "KEYS_DB", keys_db):
            for path in ("/api/users", "/api/users/u-a1"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, expected_status, (label, path, response.text))
                body = response.json()
                self.assertEqual(body.get("error"), expected_error, (label, path))
                self.assertNotIn("users", body, (label, path))
                self.assertNotIn("user", body, (label, path))
                self.assertNotIn("timeline", body, (label, path))
                self.assertNotIn("alice", response.text, (label, path))
            chat = chat_tools.tool_list_users({})
            self.assertFalse(chat["ok"], (label, chat))
            self.assertFalse(chat.get("users"), (label, chat))
            error = str(chat.get("error") or "")
            self.assertTrue(error, (label, chat))
            if expected_error == "keys_store_not_configured":
                self.assertTrue("GATEWAY_KEYS_SQLITE_PATH" in error or "配置" in error, (label, error))
            elif expected_error == "identity_model_not_ready":
                self.assertTrue("迁移" in error or "migrate" in error, (label, error))
            else:
                self.assertIn("读", error, (label, error))
                self.assertTrue("文件" in error or "权限" in error, (label, error))

    async def test_ac4_failure_closed_unconfigured(self) -> None:
        root = Path(self.tmp.name)
        await self._assert_closed("unconfigured", "", "keys_store_not_configured", 503)
        await self._assert_closed("missing-file", str(root / "absent-keys.db"), "keys_store_not_configured", 503)

    async def test_ac4_failure_closed_missing_tables(self) -> None:
        root = Path(self.tmp.name)
        old_db = root / "old-keys-136.db"
        conn = sqlite3.connect(old_db)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
            CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);
            INSERT INTO organizations VALUES ('org-a','t1','internal',1);
            """
        )
        conn.commit()
        conn.close()
        await self._assert_closed("missing-table", str(old_db), "identity_model_not_ready", 503)
        self.use_account(self.root_id, "internal")
        with mock.patch.object(main, "KEYS_DB", str(old_db)):
            response = await self.client.get("/api/users")
            detail = str(response.json().get("detail") or "")
            self.assertIn("admin migrate --keys", detail)
            self.assertIn("users", detail)

    async def test_ac4_failure_closed_missing_columns(self) -> None:
        root = Path(self.tmp.name)
        missing_col = root / "missing-column-136.db"
        shutil.copyfile(self.keys, missing_col)
        conn = sqlite3.connect(missing_col)
        conn.execute("ALTER TABLE users DROP COLUMN status")
        conn.commit()
        conn.close()
        await self._assert_closed("missing-column", str(missing_col), "identity_model_not_ready", 503)
        self.use_account(self.root_id, "internal")
        with mock.patch.object(main, "KEYS_DB", str(missing_col)):
            response = await self.client.get("/api/users/u-a1")
            detail = str(response.json().get("detail") or "")
            self.assertIn("admin migrate --keys", detail)
            self.assertIn("users", detail)

    async def test_ac4_failure_closed_unreadable(self) -> None:
        root = Path(self.tmp.name)
        corrupt = root / "corrupt-keys-136.db"
        corrupt.write_bytes(b"SENTINEL-NOT-A-SQLITE-DB-136")
        await self._assert_closed("unreadable", str(corrupt), "keys_unreadable", 503)
        self.use_account(self.root_id, "internal")
        with mock.patch.object(main, "KEYS_DB", str(corrupt)):
            response = await self.client.get("/api/users")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json().get("error"), "keys_unreadable")
            self.assertTrue(str(response.json().get("detail") or ""))


class UserTimelineScopeTests(UserDirectoryBase):
    # ── AC-2：最近 20 条、来源倒序、用量为主仍满 20 条 ──────────────────────

    async def test_ac2_timeline_recent_20_usage_heavy_and_source_order(self) -> None:
        self.use_account(self.root_id, "internal")
        # 25 条可见用量事件（更新的），外加更早的变更/认证
        for index in range(25):
            self._insert_usage(f"req-usage-{index:02d}", self._iso(10 + index))
        self._insert_change("c-old-1", self._iso(1000), "org-a", ["u-a1"])
        self._insert_change("c-old-2", self._iso(1001), "org-a", ["u-a1"])
        self._insert_auth(self._iso(1002), "login_success", "u-a1", "u-a1")
        self._insert_auth(self._iso(1003), "login_failed", "u-a1", "u-a1", result="failed")

        response = await self.client.get("/api/users/u-a1")
        self.assertEqual(response.status_code, 200, response.text)
        timeline = response.json()["timeline"]
        self.assertEqual(len(timeline), 20)
        self.assertEqual(self._sources(timeline), ["usage"] * 20)
        self._assert_desc(self, timeline)
        self.assertEqual(
            [item["request_id"] for item in timeline],
            [f"req-usage-{index:02d}" for index in range(20)],
        )

        # 多来源交错：最新 5 条用量 + 之前 25 条认证，仍应返回最近 20（5 用量 + 15 认证）
        for index in range(5):
            self._insert_usage(f"req-mix-{index}", self._iso(1 + index), user_id="u-a2",
                               virtual_key_id="k-a2")
        for index in range(25):
            self._insert_auth(self._iso(50 + index), "login_success", "u-a2", "u-a2")
        mixed = await self.client.get("/api/users/u-a2")
        self.assertEqual(mixed.status_code, 200, mixed.text)
        mixed_timeline = mixed.json()["timeline"]
        self.assertEqual(len(mixed_timeline), 20)
        self.assertEqual(self._sources(mixed_timeline)[:5], ["usage"] * 5)
        self.assertEqual(self._sources(mixed_timeline)[5:], ["auth"] * 15)
        self._assert_desc(self, mixed_timeline)

    # ── AC-3：绑定组织范围：变更按 scope、用量按 org_id、先过滤再取最近 20 ──

    async def test_ac3_bound_timeline_scope_changes_exact_comma_and_usage_org_recent_20(self) -> None:
        admin_a = self._new_external_account("timeline-admin-a")
        self.add_membership(admin_a, "org-a", "org_admin")
        self.use_account(admin_a, "external")

        # 变更：只有 scope 逗号分隔后精确等于绑定组织 org-a 才返回
        self._insert_change("c-scope-a", self._iso(20), "org-a", ["u-both"])
        self._insert_change("c-scope-ba", self._iso(40), "org-b,org-a", ["u-both"])
        self._insert_change("c-scope-ab", self._iso(60), "org-a,org-b", ["u-both"])
        self._insert_change("c-scope-b-only", self._iso(1), "org-b", ["u-both"])
        self._insert_change("c-scope-prefix", self._iso(2), "org-a2,org-c", ["u-both"])
        self._insert_change("c-scope-x", self._iso(3), "xorg-a", ["u-both"])
        self._insert_change("c-scope-space", self._iso(4), "org-a ", ["u-both"])
        self._insert_change("c-scope-empty", self._iso(5), "", ["u-both"])
        self._insert_change("c-scope-null", self._iso(6), None, ["u-both"])
        self._insert_change("c-scope-other-target", self._iso(0), "org-a", ["tm-x"])

        # 认证：actor 或 target 是绑定组织启用成员（u-both 本身是 org-a 启用成员）
        self._insert_auth(self._iso(100), "login_success", "u-both", "u-both")
        self._insert_auth(self._iso(120), "login_success", "u-b1", "u-both")
        # 非本组织成员的认证事件（u-b1 只在 org-b）不是该用户本人事件，不进入该用户时间线
        self._insert_auth(self._iso(5), "login_failed", "u-b1", "u-b1", result="failed")

        # 用量：其他组织有更新的 10 条（应全部排除）；绑定组织内 15 条可见
        for index in range(10):
            self._insert_usage(f"req-b-newer-{index}", self._iso(10 + index), "u-both", "org-b", "p-b",
                               virtual_key_id="k-both-a")
        for index in range(15):
            self._insert_usage(f"req-a-visible-{index}", self._iso(140 + index * 20), "u-both", "org-a", "p-a",
                               virtual_key_id="k-both-a")

        response = await self.client.get("/api/users/u-both")
        self.assertEqual(response.status_code, 200, response.text)
        timeline = response.json()["timeline"]
        self.assertEqual(len(timeline), 20)
        self._assert_desc(self, timeline)
        self.assertEqual(self._sources(timeline)[:3], ["change"] * 3)
        self.assertEqual(self._sources(timeline)[3:5], ["auth"] * 2)
        self.assertEqual(self._sources(timeline)[5:], ["usage"] * 15)
        self.assertEqual(
            [item["change_id"] for item in timeline if item["source"] == "change"],
            ["c-scope-a", "c-scope-ba", "c-scope-ab"],
        )
        self.assertEqual(
            [item["request_id"] for item in timeline if item["source"] == "usage"],
            [f"req-a-visible-{index}" for index in range(15)],
        )
        text = json.dumps(timeline, ensure_ascii=False)
        for excluded in (
            "c-scope-b-only", "c-scope-prefix", "c-scope-x", "c-scope-space",
            "c-scope-empty", "c-scope-null", "c-scope-other-target",
            "req-b-newer-",
        ):
            self.assertNotIn(excluded, text)

    # ── AC-3：认证成员范围（含停用成员关系）──────────────────────────────────

    async def test_ac3_bound_timeline_auth_member_filter_and_disabled_membership(self) -> None:
        admin_a = self._new_external_account("auth-admin-a")
        self.add_membership(admin_a, "org-a", "org_admin")
        self.use_account(admin_a, "external")

        # u-disabled-mem 的 org-a 成员关系已停用（仍可见），org-b 成员关系启停都无关
        self._insert_auth(self._iso(10), "login_success", "u-disabled-mem", "u-b1")
        self._insert_auth(self._iso(20), "login_success", "u-disabled-mem", "u-disabled-mem")
        # 操作人是绑定组织启用成员的事件仍算本组织相关
        self._insert_auth(self._iso(30), "login_success", "u-a1", "u-disabled-mem")

        detail = await self.client.get("/api/users/u-disabled-mem")
        self.assertEqual(detail.status_code, 200, detail.text)
        auth_events = [item for item in detail.json()["timeline"] if item["source"] == "auth"]
        self.assertEqual(
            [(item["event"], item["actor_id"], item["result"]) for item in auth_events],
            [("login_success", "u-a1", "success")],
        )

        # 正常启用成员：actor 或 target 任一为本组织启用成员即保留
        self._insert_auth(self._iso(40), "login_success", "u-both", "u-b1")
        self._insert_auth(self._iso(50), "login_success", "u-b1", "u-both")
        detail_both = await self.client.get("/api/users/u-both")
        self.assertEqual(detail_both.status_code, 200, detail_both.text)
        both_auth = [item for item in detail_both.json()["timeline"] if item["source"] == "auth"]
        self.assertEqual(len(both_auth), 2, both_auth)

    # ── AC-3：动作权限裁剪且页面不整页报错；不受限角色行为不变 ─────────────

    async def test_ac3_timeline_action_permissions_and_unrestricted_unchanged(self) -> None:
        # 三个来源都有内容：较新的变更/认证/用量交错，较旧的补足数量验证裁剪先于取 20
        self._insert_change("c-perm-a", self._iso(10), "org-a", ["u-a1"])
        self._insert_change("c-perm-b", self._iso(20), "org-b", ["u-a1"])
        self._insert_change("c-perm-null-scope", self._iso(30), None, ["u-a1"])
        for index in range(10):
            self._insert_change(f"c-perm-fill-{index}", self._iso(200 + index), "org-a", ["u-a1"])
        self._insert_auth(self._iso(40), "login_success", "u-a1", "u-a1")
        for index in range(12):
            self._insert_auth(self._iso(210 + index), "login_success", "u-a1", "u-a1")
        for index in range(16):
            self._insert_usage(f"req-perm-{index:02d}", self._iso(50 + index), "u-a1", "org-a", "p-a")

        # org_member / internal_member：无 audit.read 与 usage.events.read，时间线为空但详情正常
        member = self._new_external_account("perm-member-a")
        self.add_membership(member, "org-a", "org_member")
        internal_member = self._new_internal_account("perm-int-member", "internal_member")
        self.add_membership(internal_member, "org-a", "org_member")
        for account_id, kind in ((member, "external"), (internal_member, "internal")):
            self.use_account(account_id, kind)
            detail = await self.client.get("/api/users/u-a1")
            self.assertEqual(detail.status_code, 200, (account_id, detail.text))
            body = detail.json()
            self.assertEqual(body["timeline"], [])
            self.assertEqual(body["user"]["id"], "u-a1")
            self.assertEqual({item["id"] for item in body["keys"]}, {"k-a1", "k-a2"})

        # cost_admin：#480 起时间线按审计分类裁剪（仅价格与配额类），且无认证事件与用量事件；
        # 本用例插入的变更均为 permission 分类，故时间线为空且页面 200。
        cost = self._new_internal_account("perm-cost", "cost_admin")
        self.use_account(cost, "internal")
        cost_detail = await self.client.get("/api/users/u-a1")
        self.assertEqual(cost_detail.status_code, 200, cost_detail.text)
        cost_timeline = cost_detail.json()["timeline"]
        self.assertNotIn("usage", self._sources(cost_timeline))
        self.assertNotIn("auth", self._sources(cost_timeline))
        self.assertEqual(
            [e for e in cost_timeline if e.get("source") == "change" and e.get("category") == "permission"],
            [],
            "cost_admin 只能看到价格与配额类审计事件",
        )
        self._assert_desc(self, cost_timeline)

        # 运维：#480 起时间线仅配置类与重载类，且不再返回认证事件；用量事件仍按 usage.events.read 返回
        ops = self._new_internal_account("perm-ops", "ops")
        self.use_account(ops, "internal")
        ops_detail = await self.client.get("/api/users/u-a1")
        self.assertEqual(ops_detail.status_code, 200, ops_detail.text)
        ops_timeline = ops_detail.json()["timeline"]
        self.assertNotIn("auth", self._sources(ops_timeline))
        ops_changes = [e for e in ops_timeline if e.get("source") == "change"]
        self.assertTrue(all(e.get("category") in ("config", "reload") for e in ops_changes), ops_changes)
        self.assertNotIn("c-perm-b", {e.get("change_id") for e in ops_changes})
        self.assertNotIn("c-perm-null-scope", {e.get("change_id") for e in ops_changes})
        self.assertIn("usage", self._sources(ops_timeline))

    # ── AC-3：项目范围与缺列失败关闭 ───────────────────────────────────────

    async def test_ac3_timeline_project_scope_and_missing_columns_fail_closed(self) -> None:
        admin_a = self._new_external_account("col-admin-a")
        self.add_membership(admin_a, "org-a", "org_admin")
        self.use_account(admin_a, "external")
        self._insert_change("c-col-a", self._iso(10), "org-a", ["u-both"])
        self._insert_auth(self._iso(20), "login_success", "u-both", "u-both")

        # 项目范围：组织成员带项目范围时用量再按 project_id 限定
        self._insert_usage("req-proj-in", self._iso(30), "u-both", "org-a", "p-scoped",
                           virtual_key_id="k-both-a")
        self._insert_usage("req-proj-out", self._iso(40), "u-both", "org-a", "p-a",
                           virtual_key_id="k-both-a")
        self._insert_usage("req-proj-other-org", self._iso(50), "u-both", "org-b", "p-scoped",
                           virtual_key_id="k-both-a")
        self._insert_usage("req-proj-null", self._iso(60), "u-both", "org-a", None,
                           virtual_key_id="k-both-a")
        project_scope = {
            "unrestricted": False, "invalid": False, "org_id": "org-a", "org_ids": ["org-a"],
            "projects": ["p-scoped"], "scope_kind": "project", "role": "org_admin", "admin_org_ids": ["org-a"],
        }
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=project_scope):
            scoped = await self.client.get("/api/users/u-both")
            self.assertEqual(scoped.status_code, 200, scoped.text)
            usage_ids = [item["request_id"] for item in scoped.json()["timeline"] if item["source"] == "usage"]
            self.assertEqual(usage_ids, ["req-proj-in"])

        # 项目范围 + 用量库缺 project_id 列：用量来源不返回（失败关闭），其余来源正常
        root = Path(self.tmp.name)
        usage_no_project = root / "usage-no-project-136.db"
        conn = sqlite3.connect(usage_no_project)
        conn.execute(
            "CREATE TABLE usage_events (request_id TEXT, ts TEXT, user_id TEXT, org_id TEXT, team_id TEXT, "
            "model TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, virtual_key_id TEXT)"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(usage_no_project)
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, user_id, org_id, team_id, model, status_code, "
            "tokens_in, tokens_out, virtual_key_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("req-no-project-col", self._iso(25), "u-both", "org-a", "tm-a", "m-alpha", 200, 1, 1, "k-both-a"),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "USAGE_DB", str(usage_no_project)), \
                mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=project_scope):
            no_project = await self.client.get("/api/users/u-both")
            self.assertEqual(no_project.status_code, 200, no_project.text)
            self.assertNotIn("usage", self._sources(no_project.json()["timeline"]))

        # 绑定组织角色 + 用量库缺 org_id 列：用量来源不返回（失败关闭），变更/认证仍在
        usage_no_org = root / "usage-no-org-136.db"
        conn = sqlite3.connect(usage_no_org)
        conn.execute(
            "CREATE TABLE usage_events (request_id TEXT, ts TEXT, user_id TEXT, team_id TEXT, project_id TEXT, "
            "model TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, virtual_key_id TEXT)"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(usage_no_org)
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, user_id, team_id, project_id, model, status_code, "
            "tokens_in, tokens_out, virtual_key_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("req-no-org-col", self._iso(25), "u-both", "tm-a", "p-a", "m-alpha", 200, 1, 1, "k-both-a"),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "USAGE_DB", str(usage_no_org)):
            no_org = await self.client.get("/api/users/u-both")
            self.assertEqual(no_org.status_code, 200, no_org.text)
            sources = self._sources(no_org.json()["timeline"])
            self.assertNotIn("usage", sources)
            self.assertIn("change", sources)
            self.assertIn("auth", sources)

        # 绑定组织角色 + 登记库 admin_changes 缺 scope 列：变更来源不返回（失败关闭）
        registry_no_scope = root / "registry-no-scope-136.db"
        conn = sqlite3.connect(registry_no_scope)
        conn.execute(
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, "
            "reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]', "
            "category TEXT NOT NULL DEFAULT 'config', detail TEXT NOT NULL DEFAULT '', "
            "changes_json TEXT NOT NULL DEFAULT '[]')"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(registry_no_scope)
        items = json.dumps([{"op": "user.upsert", "id": "u-both"}], ensure_ascii=False)
        conn.execute(
            "INSERT INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, changes_json) "
            "VALUES (?,?,?,?,'applied',?,?,?)",
            ("c-no-scope-col", self._iso(15), "root", "缺列测试", items, "permission", items),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "REGISTRY_DB", str(registry_no_scope)):
            no_scope = await self.client.get("/api/users/u-both")
            self.assertEqual(no_scope.status_code, 200, no_scope.text)
            sources = self._sources(no_scope.json()["timeline"])
            self.assertNotIn("change", sources)
            self.assertIn("auth", sources)
            self.assertIn("usage", sources)

    # ── AC-3：变更扫描先按 scope 过滤再取最近 200 行 ─────────────────────────

    async def test_ac3_timeline_change_scan_filters_before_limit(self) -> None:
        admin_a = self._new_external_account("limit-admin-a")
        self.add_membership(admin_a, "org-a", "org_admin")
        self.use_account(admin_a, "external")
        # 205 条更新的其他组织变更 + 1 条更早的本组织变更：本组织变更不能被 200 行扫描上限挤掉
        for index in range(205):
            self._insert_change(f"c-other-{index:03d}", self._iso(1 + index), "org-b", ["u-a1"])
        self._insert_change("c-bound-old", self._iso(500), "org-a", ["u-a1"])

        response = await self.client.get("/api/users/u-a1")
        self.assertEqual(response.status_code, 200, response.text)
        change_ids = [item["change_id"] for item in response.json()["timeline"] if item["source"] == "change"]
        self.assertEqual(change_ids, ["c-bound-old"])


if __name__ == "__main__":
    unittest.main()
