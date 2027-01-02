"""#521 用户团队归属按可见范围裁剪：接口与多角色回归测试。

测试方案：docs/test/521-用户团队归属按可见范围裁剪.md
本文件只放测试、测试夹具(Mock)与断言，不改实现；临时 SQLite 与 ASGI 真路由。
不写死绝对日期与固定端口；账号通过直接建行避免口令哈希耗时，会话由 PortalTestBase 桩提供。
"""

from __future__ import annotations

import shutil
import sqlite3
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import server.main as main
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from tests.backend.portal_fixture import PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-521-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-521-"
NOTE_SENTINEL = "SENTINEL-NOTE-521-"

# 绑定 org-a 的受限角色在用户甲详情/目录中可见的团队（按 team_id 排序）
VISIBLE_A_TEAMS = ["tm-a", "tm-a-off", "tm-a2"]
# 不受限角色看到的全部团队成员关系（含停用组织、独立团队与孤立成员关系，按 team_id 排序）
ALL_TEAMS = ["tm-a", "tm-a-off", "tm-a2", "tm-b", "tm-ind", "tm-offorg", "tm-orphan"]
OUT_OF_SCOPE_TEAM_IDS = ["tm-b", "tm-ind", "tm-offorg", "tm-orphan"]
OUT_OF_SCOPE_TEAM_NAMES = ["团队B", "独立团队", "停用组织团队"]

ORG_A_USERS = ["u-bing", "u-jia", "u-orphan-only", "u-scope-only", "u-yi"]
ORG_B_USERS = ["u-ding", "u-jia"]
ALL_USERS = ["u-bing", "u-ding", "u-jia", "u-off-org", "u-orphan-only", "u-scope-only", "u-yi"]


class UserTeamAttributionBase(PortalTestBase):
    """在 PortalTestBase 临时库上铺 #521 多组织、多团队与孤立成员关系夹具。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self._seed_identity_world()
        self._seed_accounts()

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
            DELETE FROM organizations;
            """
        )
        conn.executemany(
            "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES (?,?,?,?,?)",
            [
                ("org-a", "t1", "internal", 1, "研发"),
                ("org-b", "t1", "external", 1, "外部"),
                ("org-off", "t1", "external", 0, "停用组织"),
            ],
        )
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES (?,?,?,?,?,?,?)",
            [
                ("u-bing", "t1", "internal", "bing", "用户丙", 1, "active"),
                ("u-ding", "t1", "external", "ding", "用户丁", 1, "active"),
                ("u-jia", "t1", "internal", "jia", "用户甲", 1, "active"),
                ("u-off-org", "t1", "external", "geng", "用户庚", 1, "active"),
                ("u-orphan-only", "t1", "internal", "wu", "用户戊", 1, "active"),
                ("u-scope-only", "t1", "internal", "ji", "用户己", 1, "active"),
                ("u-yi", "t1", "internal", "yi", "用户乙", 1, "active"),
            ],
        )
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                ("u-bing", "org-a", "org_member", 1),
                ("u-ding", "org-b", "org_member", 1),
                ("u-jia", "org-a", "org_member", 1),
                ("u-jia", "org-b", "org_member", 1),
                ("u-off-org", "org-off", "org_member", 1),
                ("u-orphan-only", "org-a", "org_member", 1),
                ("u-scope-only", "org-a", "org_member", 1),
                ("u-yi", "org-a", "org_member", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO teams (id, tenant_id, organization_id, name, enabled) VALUES (?,?,?,?,?)",
            [
                ("tm-a", "t1", "org-a", "团队A", 1),
                ("tm-a-off", "t1", "org-a", "团队A停用", 0),
                ("tm-a2", "t1", "org-a", "团队A二组", 1),
                ("tm-b", "t1", "org-b", "团队B", 1),
                ("tm-ind", "t1", None, "独立团队", 1),
                ("tm-offorg", "t1", "org-off", "停用组织团队", 1),
                # tm-orphan 故意不建行：team_memberships 里的孤立关系必须按不可见失败关闭
            ],
        )
        conn.executemany(
            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES (?,?,?,?,?,?,?)",
            [
                ("p-a", "t1", "tm-a", None, "项目 A", None, 1),
                ("p-b", "t1", "tm-b", None, "项目 B", None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "u-jia", "admin", 1),
                ("tm-a-off", "u-jia", "user", 1),
                ("tm-a2", "u-jia", "user", 0),
                ("tm-a2", "u-yi", "user", 1),
                ("tm-b", "u-jia", "user", 1),
                ("tm-b", "u-scope-only", "user", 1),
                ("tm-ind", "u-jia", "user", 1),
                ("tm-ind", "u-scope-only", "user", 1),
                ("tm-offorg", "u-jia", "user", 1),
                ("tm-offorg", "u-scope-only", "user", 1),
                ("tm-offorg", "u-off-org", "user", 1),
                ("tm-orphan", "u-jia", "user", 1),
                ("tm-orphan", "u-orphan-only", "user", 1),
            ],
        )
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, note, "
            "user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "k-521-jia",
                "t1",
                HASH_SENTINEL + "JIA",
                1,
                PREFIX_SENTINEL + "JIA",
                NOTE_SENTINEL + "JIA",
                "u-jia",
                "org-a",
                "tm-a",
                "p-a",
                None,
                0,
            ),
        )
        conn.commit()
        conn.close()

    def _new_account(self, login_name: str, kind: str, role: str | None = None) -> str:
        account, _ = self.store.create_account(
            login_name, kind, login_name, created_by=self.root_id, invite=False
        )
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

    def _add_team_membership(self, team_id: str, user_id: str, role: str = "admin", enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            (team_id, user_id, role, enabled),
        )
        conn.commit()
        conn.close()

    def _seed_accounts(self) -> None:
        # 不受限内部固定四角色
        self.ops_id = self._new_account("ops521", "internal", "ops")
        self.cost_id = self._new_account("cost521", "internal", "cost_admin")
        self.readonly_id = self._new_account("readonly521", "internal", "internal_readonly")

        # 绑定 org-a 的受限角色
        self.org_admin_a = self._new_account("org-admin-a-521", "external")
        self.add_membership(self.org_admin_a, "org-a", "org_admin")
        self.org_member_a = self._new_account("org-member-a-521", "external")
        self.add_membership(self.org_member_a, "org-a", "org_member")
        self.team_admin_a = self._new_account("team-admin-a-521", "external")
        self.add_membership(self.team_admin_a, "org-a", "org_member")
        # 团队管理员只管理 tm-a；加入团队会让 scope.projects 收窄到 p-a，用于验证团队可见不随项目范围收窄
        self._add_team_membership("tm-a", self.team_admin_a, "admin", 1)
        self.internal_member_a = self._new_account("int-member-a-521", "internal", "internal_member")
        self.add_membership(self.internal_member_a, "org-a", "org_member")

        # 绑定 org-b 的受限角色
        self.admin_b = self._new_account("org-admin-b-521", "external")
        self.add_membership(self.admin_b, "org-b", "org_admin")

        # 无绑定 / 绑定失效（成员关系停用或所在组织停用）
        self.no_binding = self._new_account("no-binding-521", "external")
        self.disabled_membership_admin = self._new_account("stale-membership-521", "external")
        self.add_membership(self.disabled_membership_admin, "org-a", "org_admin", enabled=0)
        self.disabled_org_admin = self._new_account("stale-org-521", "external")
        self.add_membership(self.disabled_org_admin, "org-off", "org_admin", enabled=1)
        self.stale_internal_member = self._new_account("stale-int-member-521", "internal", "internal_member")
        self.add_membership(self.stale_internal_member, "org-a", "org_member", enabled=0)

    # ── 断言助手 ────────────────────────────────────────────────────────────

    def _assert_no_out_of_scope_teams(self, text: str) -> None:
        for sentinel in OUT_OF_SCOPE_TEAM_IDS + OUT_OF_SCOPE_TEAM_NAMES:
            self.assertNotIn(sentinel, text, "受限角色响应不得包含范围外团队：" + sentinel)

    def _assert_no_secret_sentinels(self, test: unittest.TestCase, text: str) -> None:
        for sentinel in (
            HASH_SENTINEL,
            PREFIX_SENTINEL,
            NOTE_SENTINEL,
            "key_hash",
            "key_prefix",
            '"note"',
        ):
            test.assertNotIn(sentinel, text, "响应不得包含密钥敏感字段或哨兵：" + sentinel)

    @staticmethod
    def _team_ids(body: dict) -> list[str]:
        return [row["team_id"] for row in body["teams"]]

    def _assert_bound_roles(self) -> list[tuple[str, str]]:
        return [
            (self.org_admin_a, "external"),
            (self.org_member_a, "external"),
            (self.team_admin_a, "external"),
            (self.internal_member_a, "internal"),
        ]

    def _assert_unrestricted_roles(self) -> list[tuple[str, str]]:
        return [
            (self.root_id, "internal"),
            (self.ops_id, "internal"),
            (self.cost_id, "internal"),
            (self.readonly_id, "internal"),
        ]


class UserTeamAttributionApiTests(UserTeamAttributionBase):
    # ── AC-1：用户详情内嵌团队归属按可见范围裁剪 ─────────────────────────────

    async def test_ac1_detail_teams_cropped_for_bound_roles(self) -> None:
        expected_rows = {
            "tm-a": {
                "team_id": "tm-a",
                "user_id": "u-jia",
                "role": "admin",
                "enabled": True,
                "team_name": "团队A",
            },
            "tm-a-off": {
                "team_id": "tm-a-off",
                "user_id": "u-jia",
                "role": "user",
                "enabled": True,
                "team_name": "团队A停用",
            },
            "tm-a2": {
                "team_id": "tm-a2",
                "user_id": "u-jia",
                "role": "user",
                "enabled": False,
                "team_name": "团队A二组",
            },
        }
        for account_id, kind in self._assert_bound_roles():
            self.use_account(account_id, kind)
            response = await self.client.get("/api/users/u-jia")
            self.assertEqual(response.status_code, 200, (account_id, response.text))
            body = response.json()
            # 只含绑定组织 org-a 内团队：含停用团队、含停用成员关系，整行不含范围外团队
            self.assertEqual(self._team_ids(body), VISIBLE_A_TEAMS, account_id)
            self.assertEqual(body["user"]["team_ids"], VISIBLE_A_TEAMS, account_id)
            self.assertEqual(len(body["teams"]), len(body["user"]["team_ids"]), account_id)
            rows = {row["team_id"]: row for row in body["teams"]}
            for team_id in VISIBLE_A_TEAMS:
                self.assertEqual(rows[team_id], expected_rows[team_id], (account_id, team_id))
            self._assert_no_out_of_scope_teams(response.text)
            self._assert_no_secret_sentinels(self, response.text)

            # 只有范围内团队的用户乙、无团队用户丙、仅孤立/范围外团队用户不泄露
            yi = await self.client.get("/api/users/u-yi")
            self.assertEqual(yi.status_code, 200, (account_id, yi.text))
            self.assertEqual(self._team_ids(yi.json()), ["tm-a2"], account_id)
            self.assertEqual(yi.json()["user"]["team_ids"], ["tm-a2"], account_id)
            for user_id in ("u-bing", "u-orphan-only", "u-scope-only"):
                detail = await self.client.get("/api/users/" + user_id)
                self.assertEqual(detail.status_code, 200, (account_id, user_id, detail.text))
                self.assertEqual(self._team_ids(detail.json()), [], (account_id, user_id))
                self.assertEqual(detail.json()["user"]["team_ids"], [], (account_id, user_id))
                self._assert_no_out_of_scope_teams(detail.text)

        # 绑定 org-b 的组织管理员：甲可见，但只看到 org-b 的 tm-b
        self.use_account(self.admin_b, "external")
        body_b = (await self.client.get("/api/users/u-jia")).json()
        self.assertEqual(self._team_ids(body_b), ["tm-b"])
        self.assertEqual(body_b["user"]["team_ids"], ["tm-b"])
        self.assertEqual(body_b["teams"][0]["team_name"], "团队B")

    async def test_ac1_detail_unrestricted_roles_keep_all_teams(self) -> None:
        for account_id, kind in self._assert_unrestricted_roles():
            self.use_account(account_id, kind)
            response = await self.client.get("/api/users/u-jia")
            self.assertEqual(response.status_code, 200, (account_id, response.text))
            body = response.json()
            self.assertEqual(self._team_ids(body), ALL_TEAMS, account_id)
            self.assertEqual(body["user"]["team_ids"], ALL_TEAMS, account_id)
            rows = {row["team_id"]: row for row in body["teams"]}
            # 不受限原样：停用团队、停用组织团队、独立团队与孤立成员关系都保留
            self.assertEqual(
                set(rows["tm-a-off"]),
                {"team_id", "user_id", "role", "enabled", "team_name"},
            )
            self.assertEqual(rows["tm-a-off"]["team_name"], "团队A停用")
            self.assertEqual(rows["tm-offorg"]["team_name"], "停用组织团队")
            self.assertEqual(rows["tm-ind"]["team_name"], "独立团队")
            self.assertIsNone(rows["tm-orphan"]["team_name"])
            self.assertFalse(rows["tm-a2"]["enabled"])

            yi = (await self.client.get("/api/users/u-yi")).json()
            self.assertEqual(self._team_ids(yi), ["tm-a2"])
            bing = (await self.client.get("/api/users/u-bing")).json()
            self.assertEqual(bing["user"]["team_ids"], [])
            orphan = (await self.client.get("/api/users/u-orphan-only")).json()
            self.assertEqual(self._team_ids(orphan), ["tm-orphan"])
            scope_only = (await self.client.get("/api/users/u-scope-only")).json()
            self.assertEqual(self._team_ids(scope_only), ["tm-b", "tm-ind", "tm-offorg"])
            self._assert_no_secret_sentinels(self, response.text)

    async def test_ac1_cross_scope_team_detail_404_matches_missing(self) -> None:
        # 回归：跨范围/不存在/孤立/独立团队详情统一 404 team_not_found，绑定范围内团队含停用团队可读
        self.use_account(self.org_admin_a, "external")
        visible = await self.client.get("/api/teams/tm-a")
        self.assertEqual(visible.status_code, 200, visible.text)
        self.assertEqual(visible.json()["team"]["id"], "tm-a")
        disabled_team = await self.client.get("/api/teams/tm-a-off")
        self.assertEqual(disabled_team.status_code, 200, disabled_team.text)

        ghost = await self.client.get("/api/teams/tm-ghost")
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(ghost.json(), {"error": "team_not_found"})
        for team_id in ("tm-b", "tm-ind", "tm-offorg", "tm-orphan"):
            response = await self.client.get("/api/teams/" + team_id)
            self.assertEqual(response.status_code, 404, (team_id, response.text))
            self.assertEqual(response.json(), ghost.json(), "跨范围团队详情必须与不存在同一响应：" + team_id)

        self.use_account(self.admin_b, "external")
        self.assertEqual((await self.client.get("/api/teams/tm-b")).status_code, 200)
        self.assertEqual((await self.client.get("/api/teams/tm-a")).status_code, 404)

        self.use_account(self.root_id, "internal")
        self.assertEqual((await self.client.get("/api/teams/tm-b")).status_code, 200)
        self.assertEqual((await self.client.get("/api/teams/tm-ind")).status_code, 200)
        self.assertEqual((await self.client.get("/api/teams/tm-offorg")).status_code, 200)
        missing = await self.client.get("/api/teams/tm-ghost")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"error": "team_not_found"})

    # ── AC-2：用户目录团队归属与按团队筛选同口径裁剪 ─────────────────────────

    async def test_ac2_directory_and_team_filter_cropped_for_bound_roles(self) -> None:
        expected_team_ids = {
            "u-bing": [],
            "u-jia": VISIBLE_A_TEAMS,
            "u-orphan-only": [],
            "u-scope-only": [],
            "u-yi": ["tm-a2"],
        }
        for account_id, kind in self._assert_bound_roles():
            self.use_account(account_id, kind)
            listing = await self.client.get("/api/users")
            self.assertEqual(listing.status_code, 200, (account_id, listing.text))
            users = listing.json()["users"]
            self.assertEqual([row["id"] for row in users], ORG_A_USERS, account_id)
            for row in users:
                self.assertEqual(row["team_ids"], expected_team_ids[row["id"]], (account_id, row["id"]))
            self._assert_no_out_of_scope_teams(listing.text)
            self._assert_no_secret_sentinels(self, listing.text)

            # 可见团队筛选命中（含停用成员关系与停用团队）
            for team_id, expected in (
                ("tm-a", ["u-jia"]),
                ("tm-a2", ["u-jia", "u-yi"]),
                ("tm-a-off", ["u-jia"]),
            ):
                resp = await self.client.get("/api/users?" + urlencode({"team": team_id}))
                self.assertEqual(resp.status_code, 200, (account_id, team_id, resp.text))
                self.assertEqual([r["id"] for r in resp.json()["users"]], expected, (account_id, team_id))

            # 范围外团队、不存在团队、孤立成员关系筛选：空结果、不报错、不命中可见用户
            ghost = await self.client.get("/api/users?" + urlencode({"team": "tm-ghost"}))
            self.assertEqual(ghost.status_code, 200, (account_id, ghost.text))
            self.assertEqual(ghost.json()["users"], [])
            self.assertEqual(set(ghost.json()), {"sampled_at", "users"})
            self.assertNotIn("error", ghost.json())
            for team_id in ("tm-b", "tm-ind", "tm-offorg", "tm-orphan"):
                resp = await self.client.get("/api/users?" + urlencode({"team": team_id}))
                self.assertEqual(resp.status_code, 200, (account_id, team_id, resp.text))
                self.assertEqual(resp.json()["users"], [], (account_id, team_id))
                self.assertEqual(resp.json()["users"], ghost.json()["users"], (account_id, team_id))
                self._assert_no_out_of_scope_teams(resp.text)

            # 与关键词、状态、组织组合固定；空 team 忽略回到可见全量
            combined = await self.client.get(
                "/api/users?" + urlencode({"team": "tm-a", "status": "active", "q": "jia"})
            )
            self.assertEqual(combined.status_code, 200, combined.text)
            self.assertEqual([r["id"] for r in combined.json()["users"]], ["u-jia"])
            combined_yi = await self.client.get(
                "/api/users?" + urlencode({"team": "tm-a2", "org": "org-a", "q": "yi"})
            )
            self.assertEqual([r["id"] for r in combined_yi.json()["users"]], ["u-yi"])
            cleared = await self.client.get("/api/users?team=")
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertEqual([r["id"] for r in cleared.json()["users"]], ORG_A_USERS)

    async def test_ac2_directory_and_filter_unrestricted_unchanged(self) -> None:
        expected_team_ids = {
            "u-bing": [],
            "u-ding": [],
            "u-jia": ALL_TEAMS,
            "u-off-org": ["tm-offorg"],
            "u-orphan-only": ["tm-orphan"],
            "u-scope-only": ["tm-b", "tm-ind", "tm-offorg"],
            "u-yi": ["tm-a2"],
        }
        for account_id, kind in self._assert_unrestricted_roles():
            self.use_account(account_id, kind)
            listing = await self.client.get("/api/users")
            self.assertEqual(listing.status_code, 200, (account_id, listing.text))
            users = listing.json()["users"]
            self.assertEqual([row["id"] for row in users], ALL_USERS, account_id)
            for row in users:
                self.assertEqual(row["team_ids"], expected_team_ids[row["id"]], (account_id, row["id"]))
            for team_id, expected in (
                ("tm-b", ["u-jia", "u-scope-only"]),
                ("tm-ind", ["u-jia", "u-scope-only"]),
                ("tm-offorg", ["u-jia", "u-off-org", "u-scope-only"]),
                ("tm-orphan", ["u-jia", "u-orphan-only"]),
                ("tm-a2", ["u-jia", "u-yi"]),
                ("tm-ghost", []),
            ):
                resp = await self.client.get("/api/users?" + urlencode({"team": team_id}))
                self.assertEqual(resp.status_code, 200, (account_id, team_id, resp.text))
                self.assertEqual([r["id"] for r in resp.json()["users"]], expected, (account_id, team_id))
            cleared = await self.client.get("/api/users?team=")
            self.assertEqual([r["id"] for r in cleared.json()["users"]], ALL_USERS)

    async def test_ac2_chat_list_users_unchanged_and_bound_roles_denied(self) -> None:
        # 对话 list_users 仅内部固定四角色可达：保持原始展示与筛选
        self.use_account(self.root_id, "internal")
        cases = [{}, {"team": "tm-b"}, {"team": "tm-orphan"}, {"q": "jia"}]
        for params in cases:
            page = await self.client.get("/api/users?" + urlencode(params))
            self.assertEqual(page.status_code, 200, (params, page.text))
            page_rows = page.json()["users"]
            chat = chat_tools.tool_list_users(params)
            self.assertTrue(chat["ok"], (params, chat))
            self.assertEqual([r["id"] for r in chat["users"]], [r["id"] for r in page_rows], params)
            for chat_row, page_row in zip(chat["users"], page_rows):
                self.assertEqual(chat_row["team_ids"], page_row["team_ids"], (params, chat_row["id"]))
            via_tool = main_chat_run_tool("list_users", params, role="platform_admin", account_id=self.root_id)
            self.assertTrue(via_tool["ok"], (params, via_tool))
            self.assertEqual([r["id"] for r in via_tool["users"]], [r["id"] for r in page_rows], params)

        jia = chat_tools.tool_list_users({"q": "jia"})["users"][0]
        self.assertEqual(jia["team_ids"], ALL_TEAMS)

        # A2UI「团队」列保持原样：按 list_users 返回的 team_ids 拼接，不另做裁剪
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_users", chat_tools.tool_list_users({}), "p521")
        self.assertEqual(diagnostics, [])
        table = next(block for block in blocks if block.get("component") == "Table")
        team_col = table["columns"].index("团队")
        a2ui_rows = {row[0]: row for row in table["rows"]}
        self.assertEqual(a2ui_rows["u-jia"][team_col], "、".join(ALL_TEAMS))
        self.assertEqual(a2ui_rows["u-bing"][team_col], "—")
        self.assertEqual(a2ui_rows["u-yi"][team_col], "tm-a2")

        for role in ("ops", "cost_admin", "internal_readonly"):
            result = main_chat_run_tool("list_users", {"team": "tm-b"}, role=role)
            self.assertTrue(result["ok"], (role, result))
            self.assertEqual([r["id"] for r in result["users"]], ["u-jia", "u-scope-only"], role)
            self.assertEqual(result["users"][0]["team_ids"], ALL_TEAMS, role)

        # 受限角色无 chat.use，工具层同样拒绝且无数据
        for role in ("org_admin", "org_member", "internal_member", "machine"):
            denied = main_chat_run_tool("list_users", {}, role=role)
            self.assertFalse(denied["ok"], (role, denied))
            self.assertIn("权限", denied["error"], (role, denied))
            self.assertFalse(denied.get("users"), (role, denied))
        self.use_account(self.org_admin_a, "external")
        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.status_code, 403, info.text)
        self.assertEqual(info.json()["action"], "chat.use")
        self.assertNotIn("list_users", info.text)

    # ── AC-3：受限范围、绑定规则与失败关闭不变 ──────────────────────────────

    async def test_ac3_team_admin_scoped_by_bound_org_not_managed_team(self) -> None:
        scope = main.bindings_module.scope_for_ctx(main, {"account_id": self.team_admin_a})
        self.assertEqual(scope.get("role"), "org_member")
        self.assertEqual(scope.get("projects"), ["p-a"], "夹具：团队管理员数据范围应已按所在团队收窄到 p-a")

        self.use_account(self.team_admin_a, "external")
        detail = await self.client.get("/api/users/u-jia")
        self.assertEqual(detail.status_code, 200, detail.text)
        # 团队管理员按绑定组织范围裁剪，不按所管理团队（仅管理 tm-a）或项目范围收窄
        self.assertEqual(self._team_ids(detail.json()), VISIBLE_A_TEAMS)
        self.assertEqual(detail.json()["user"]["team_ids"], VISIBLE_A_TEAMS)
        self._assert_no_out_of_scope_teams(detail.text)

        listing = await self.client.get("/api/users")
        jia = next(row for row in listing.json()["users"] if row["id"] == "u-jia")
        self.assertEqual(jia["team_ids"], VISIBLE_A_TEAMS)
        hit = await self.client.get("/api/users?" + urlencode({"team": "tm-a2"}))
        self.assertEqual([r["id"] for r in hit.json()["users"]], ["u-jia", "u-yi"])
        missed = await self.client.get("/api/users?" + urlencode({"team": "tm-b"}))
        self.assertEqual(missed.json()["users"], [])
        # 同组织内非本管理团队的详情按绑定组织可见，跨组织仍 404
        self.assertEqual((await self.client.get("/api/teams/tm-a2")).status_code, 200)
        self.assertEqual((await self.client.get("/api/teams/tm-b")).status_code, 404)

    async def test_ac3_user_visibility_rules_unchanged(self) -> None:
        # 用户可见性规则不变：跨范围用户、停用组织用户与不存在用户同 404 且无内容泄露
        self.use_account(self.org_admin_a, "external")
        ghost = await self.client.get("/api/users/u-ghost")
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(ghost.json(), {"error": "user_not_found"})
        for user_id in ("u-ding", "u-off-org"):
            cross = await self.client.get("/api/users/" + user_id)
            self.assertEqual(cross.status_code, 404, (user_id, cross.text))
            self.assertEqual(cross.json(), ghost.json(), "跨范围用户必须与不存在用户同一响应：" + user_id)
            self.assertNotIn(user_id, cross.text)

        # 组织归属按 #482 Q2（产品总监确认 8297250156，同意纳入 #482 按绑定范围二次裁剪）与 #522 设计
        #（用户组织归属按可见范围裁剪）收敛为裁剪口径：绑定 org-a 的四类受限角色看双组织用户甲只保留 org-a 整行，
        # 组织数等于可见组织清单条数。
        for account_id, kind in self._assert_bound_roles():
            self.use_account(account_id, kind)
            detail = await self.client.get("/api/users/u-jia")
            self.assertEqual(detail.status_code, 200, (account_id, detail.text))
            body = detail.json()
            self.assertEqual(body["user"]["org_ids"], ["org-a"], account_id)
            self.assertEqual(
                body["organizations"],
                [
                    {
                        "user_id": "u-jia",
                        "organization_id": "org-a",
                        "user_role": "org_member",
                        "enabled": True,
                        "organization_name": "研发",
                    }
                ],
                account_id,
            )
            self.assertEqual(len(body["organizations"]), len(body["user"]["org_ids"]), account_id)
            self.assertNotIn("org-b", detail.text, "受限角色响应不得泄露范围外组织：" + account_id)
            self._assert_no_secret_sentinels(self, detail.text)

            # 仅属 org-a 且无团队的用户丙仍可见：组织只留 org-a 整行，团队归属仍为空
            bing = await self.client.get("/api/users/u-bing")
            self.assertEqual(bing.status_code, 200, (account_id, bing.text))
            bing_body = bing.json()
            self.assertEqual(bing_body["user"]["org_ids"], ["org-a"], account_id)
            self.assertEqual(
                bing_body["organizations"],
                [
                    {
                        "user_id": "u-bing",
                        "organization_id": "org-a",
                        "user_role": "org_member",
                        "enabled": True,
                        "organization_name": "研发",
                    }
                ],
                account_id,
            )
            self.assertEqual(len(bing_body["organizations"]), len(bing_body["user"]["org_ids"]), account_id)
            self.assertEqual(bing_body["teams"], [], account_id)
            self.assertEqual(bing_body["user"]["team_ids"], [], account_id)
            self.assertNotIn("org-b", bing.text, "受限角色响应不得泄露范围外组织：" + account_id)

        # 不受限四角色对照：组织归属仍为原始全量（org-a 与 org-b 整行）
        for account_id, kind in self._assert_unrestricted_roles():
            self.use_account(account_id, kind)
            unrestricted = await self.client.get("/api/users/u-jia")
            self.assertEqual(unrestricted.status_code, 200, (account_id, unrestricted.text))
            full = unrestricted.json()
            self.assertEqual(full["user"]["org_ids"], ["org-a", "org-b"], account_id)
            self.assertEqual(
                full["organizations"],
                [
                    {
                        "user_id": "u-jia",
                        "organization_id": "org-a",
                        "user_role": "org_member",
                        "enabled": True,
                        "organization_name": "研发",
                    },
                    {
                        "user_id": "u-jia",
                        "organization_id": "org-b",
                        "user_role": "org_member",
                        "enabled": True,
                        "organization_name": "外部",
                    },
                ],
                account_id,
            )
            self.assertEqual(len(full["organizations"]), len(full["user"]["org_ids"]), account_id)

        # 绑定 org-b 的组织管理员：甲只保留 org-b 整行；用户可见范围不变
        self.use_account(self.admin_b, "external")
        detail_b = await self.client.get("/api/users/u-jia")
        self.assertEqual(detail_b.status_code, 200, detail_b.text)
        body_b = detail_b.json()
        self.assertEqual(body_b["user"]["org_ids"], ["org-b"])
        self.assertEqual(
            body_b["organizations"],
            [
                {
                    "user_id": "u-jia",
                    "organization_id": "org-b",
                    "user_role": "org_member",
                    "enabled": True,
                    "organization_name": "外部",
                }
            ],
        )
        self.assertEqual(len(body_b["organizations"]), len(body_b["user"]["org_ids"]))
        self.assertNotIn("org-a", detail_b.text, "org-b 管理员响应不得泄露 org-a")
        listing_b = await self.client.get("/api/users")
        self.assertEqual([r["id"] for r in listing_b.json()["users"]], ORG_B_USERS)
        cross_b = await self.client.get("/api/users/u-yi")
        self.assertEqual(cross_b.status_code, 404, cross_b.text)
        self.assertEqual(cross_b.json(), ghost.json())

        # 无绑定 / 绑定失效（成员关系停用或组织停用）：拒绝且不返回任何用户数据
        for account_id, kind, reason in (
            (self.no_binding, "external", "no_role"),
            (self.disabled_membership_admin, "external", "no_role"),
            (self.disabled_org_admin, "external", "no_role"),
            (self.stale_internal_member, "internal", "no_binding"),
        ):
            self.use_account(account_id, kind)
            for path in ("/api/users", "/api/users/u-jia"):
                denied = await self.client.get(path)
                self.assertEqual(denied.status_code, 403, (account_id, path, denied.text))
                denied_body = denied.json()
                self.assertEqual(denied_body.get("error"), "forbidden", (account_id, path))
                self.assertEqual(denied_body.get("action"), "user.read", (account_id, path))
                self.assertEqual(denied_body.get("reason"), reason, (account_id, path))
                self.assertNotIn("users", denied_body, (account_id, path))
                self.assertNotIn("user", denied_body, (account_id, path))
                self.assertNotIn("u-jia", denied.text, (account_id, path))

    async def test_ac3_bound_admin_b_team_attribution_cropped(self) -> None:
        # 绑定 org-b 的组织管理员：甲的团队归属只含 org-b 的 tm-b
        self.use_account(self.admin_b, "external")
        listing = await self.client.get("/api/users")
        jia = next(row for row in listing.json()["users"] if row["id"] == "u-jia")
        self.assertEqual(jia["team_ids"], ["tm-b"])
        detail = await self.client.get("/api/users/u-jia")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(self._team_ids(detail.json()), ["tm-b"])
        self.assertEqual(detail.json()["user"]["team_ids"], ["tm-b"])
        self.assertEqual(detail.json()["teams"][0]["team_name"], "团队B")
        for sentinel in ("tm-a", "tm-a-off", "tm-a2", "tm-ind", "tm-offorg", "tm-orphan", "团队A"):
            self.assertNotIn(sentinel, detail.text, "org-b 管理员不得看到 org-a/独立/孤立团队：" + sentinel)
        filtered = await self.client.get("/api/users?" + urlencode({"team": "tm-a"}))
        self.assertEqual(filtered.json()["users"], [])
        hit = await self.client.get("/api/users?" + urlencode({"team": "tm-b"}))
        self.assertEqual([r["id"] for r in hit.json()["users"]], ["u-jia"])

    async def test_ac3_independent_and_disabled_org_teams_hidden_from_directory_filter(self) -> None:
        self.use_account(self.org_admin_a, "external")
        # 独立团队（无所属组织）、停用组织团队、孤立成员关系、范围外团队按团队筛选都不命中
        for team_id in ("tm-ind", "tm-offorg", "tm-orphan", "tm-b"):
            filtered = await self.client.get("/api/users?" + urlencode({"team": team_id}))
            self.assertEqual(filtered.status_code, 200, (team_id, filtered.text))
            self.assertEqual(filtered.json()["users"], [], team_id)
        # 绑定组织内停用团队不因停用而隐藏（团队停用不改变可见性）
        detail = await self.client.get("/api/users/u-jia")
        rows = {row["team_id"]: row for row in detail.json()["teams"]}
        self.assertIn("tm-a-off", rows)
        self.assertEqual(rows["tm-a-off"]["team_name"], "团队A停用")

    async def test_ac3_failure_closed_missing_teams_schema_and_unreadable(self) -> None:
        root = Path(self.tmp.name)

        async def assert_closed(label: str, keys_db: str, expected_error: str, accounts) -> None:
            for account_id, kind in accounts:
                self.use_account(account_id, kind)
                with mock.patch.object(main, "KEYS_DB", keys_db):
                    for path in ("/api/users", "/api/users/u-jia"):
                        response = await self.client.get(path)
                        self.assertEqual(response.status_code, 503, (label, account_id, path, response.text))
                        body = response.json()
                        self.assertEqual(body.get("error"), expected_error, (label, account_id, path))
                        self.assertNotIn("users", body, (label, path))
                        self.assertNotIn("user", body, (label, path))
                        self.assertNotIn("teams", body, (label, path))
                        self.assertNotIn("u-jia", response.text, (label, path))

        both = ((self.root_id, "internal"), (self.org_admin_a, "external"))
        # 缺 teams 列（organization_id）：身份模型未就绪，503 失败关闭且提示迁移
        no_org_col = root / "keys-no-org-col-521.db"
        shutil.copyfile(self.keys, no_org_col)
        conn = sqlite3.connect(no_org_col)
        conn.execute("ALTER TABLE teams DROP COLUMN organization_id")
        conn.commit()
        conn.close()
        await assert_closed("missing-teams-org-column", str(no_org_col), "identity_model_not_ready", both)
        self.use_account(self.root_id, "internal")
        with mock.patch.object(main, "KEYS_DB", str(no_org_col)):
            detail = str((await self.client.get("/api/users/u-jia")).json().get("detail") or "")
            self.assertIn("admin migrate --keys", detail)
            self.assertIn("teams", detail)

        # 缺 team_memberships 表
        no_team_memberships = root / "keys-no-team-memberships-521.db"
        shutil.copyfile(self.keys, no_team_memberships)
        conn = sqlite3.connect(no_team_memberships)
        conn.execute("DROP TABLE team_memberships")
        conn.commit()
        conn.close()
        await assert_closed("missing-team-memberships", str(no_team_memberships), "identity_model_not_ready", both)

        # 身份库文件损坏读不了（不受限角色到路由层 503；受限角色在绑定校验处已失败关闭 403）
        corrupt = root / "keys-corrupt-521.db"
        corrupt.write_bytes(b"SENTINEL-NOT-A-SQLITE-DB-521")
        await assert_closed("unreadable-keys", str(corrupt), "keys_unreadable", ((self.root_id, "internal"),))
        self.use_account(self.org_admin_a, "external")
        with mock.patch.object(main, "KEYS_DB", str(corrupt)):
            denied = await self.client.get("/api/users")
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json().get("error"), "forbidden")
            self.assertNotIn("users", denied.json())


def main_chat_run_tool(name: str, args: dict, *, role: str, account_id: str | None = None) -> dict:
    from server.chat import routes as chat_routes

    return chat_routes.run_tool(name, args, role=role, account_id=account_id)


if __name__ == "__main__":
    unittest.main()
