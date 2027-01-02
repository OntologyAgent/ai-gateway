"""议题 #522：用户详情组织归属与组织数按可见范围裁剪。

测试方案：docs/test/522-用户详情组织归属与组织数裁剪.md
只写测试、测试夹具与断言，不改产品实现；身份库/管理库/登记库/用量库均用临时 SQLite，由
PortalTestBase 的 TemporaryDirectory 在用例结束时清理；全部名称与编号都是明显的测试哨兵，
不使用绝对日期或固定端口。团队字段归 #521、内嵌密钥行归 #143，本文件断言限定组织部分。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import server.main as main
from server.auth import permissions as auth_permissions
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

ORG_A = "org-522-a"
ORG_B = "org-522-b"
ORG_OFF = "org-522-off"
ORG_GHOST = "org-522-ghost"
ORG_A_NAME = "SENTINEL-522-ORG-A-NAME"
ORG_B_NAME = "SENTINEL-522-ORG-B-NAME"
ORG_OFF_NAME = "SENTINEL-522-ORG-OFF-NAME"
TEAM_A = "tm-522-a"
TEAM_B = "tm-522-b"
U_JIA = "u-522-jia"
U_YI = "u-522-yi"
U_BING = "u-522-bing"
U_ONLY_B = "u-522-onlyb"
U_GHOST = "u-522-ghost"
SENTINEL_YI_DISPLAY = "SENTINEL-522-YI-DISPLAY"
SENTINEL_BING_DISPLAY = "SENTINEL-522-BING-DISPLAY"
SENTINEL_ONLY_B_DISPLAY = "SENTINEL-522-ONLYB-DISPLAY"
SENTINEL_JIA_DISPLAY = "SENTINEL-522-JIA-DISPLAY"


class UserOrgAttributionBase(PortalTestBase):
    """在 PortalTestBase 临时库上铺 #522 的组织/用户/角色夹具。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self._seed_identity_world()
        self._accounts_cache: dict[tuple, tuple[str, str]] = {}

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
                (ORG_A, "t1", "internal", 1, ORG_A_NAME),
                (ORG_B, "t1", "external", 1, ORG_B_NAME),
                (ORG_OFF, "t1", "internal", 0, ORG_OFF_NAME),
            ],
        )
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES (?,?,?,?,?,?,?)",
            [
                (U_JIA, "t1", "internal", "jia522", SENTINEL_JIA_DISPLAY, 1, "active"),
                (U_YI, "t1", "internal", "yi522", SENTINEL_YI_DISPLAY, 1, "active"),
                (U_BING, "t1", "internal", "bing522", SENTINEL_BING_DISPLAY, 1, "active"),
                (U_ONLY_B, "t1", "internal", "onlyb522", SENTINEL_ONLY_B_DISPLAY, 1, "active"),
            ],
        )
        # 用户甲跨组织：组织甲 org_member，组织乙 org_admin；乙只在组织甲；丙没有任何组织
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                (U_JIA, ORG_A, "org_member", 1),
                (U_JIA, ORG_B, "org_admin", 1),
                (U_YI, ORG_A, "org_member", 1),
                (U_ONLY_B, ORG_B, "org_member", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (TEAM_A, "t1", ORG_A, "SENTINEL-522-TEAM-A", None, None, 1),
                (TEAM_B, "t1", ORG_B, "SENTINEL-522-TEAM-B", None, None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("p-522-a", "t1", TEAM_A, None, "SENTINEL-522-PROJECT-A", None, 1),
                ("p-522-b", "t1", TEAM_B, None, "SENTINEL-522-PROJECT-B", None, 1),
            ],
        )
        conn.commit()
        conn.close()

    def _add_team_admin(self, team_id: str, account_id: str) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            (team_id, account_id, "admin", 1),
        )
        conn.commit()
        conn.close()

    def _new_external_account(self, login_name: str) -> str:
        account, invite = self.store.create_account(login_name, "external", login_name, created_by=self.root_id)
        assert account is not None and invite is not None
        self.store.accept_invite(invite["token"], PASSWORD)
        return account["id"]

    def _new_internal_account(self, login_name: str, role: str | None) -> str:
        account, invite = self.store.create_account(login_name, "internal", login_name, created_by=self.root_id)
        assert account is not None and invite is not None
        self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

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

    def _cached_account(self, key: tuple, factory) -> tuple[str, str]:
        if key not in self._accounts_cache:
            self._accounts_cache[key] = factory()
        return self._accounts_cache[key]

    def _viewer_a(self, role_label: str) -> tuple[str, str]:
        org, team, suffix = ORG_A, TEAM_A, "a"

        def create() -> tuple[str, str]:
            if role_label == "org_admin":
                account_id = self._new_external_account(f"acct522-org-admin-{suffix}")
                self.add_membership(account_id, org, "org_admin")
                return account_id, "external"
            if role_label == "org_member":
                account_id = self._new_external_account(f"acct522-org-member-{suffix}")
                self.add_membership(account_id, org, "org_member")
                return account_id, "external"
            if role_label == "internal_member":
                account_id = self._new_internal_account(f"acct522-internal-member-{suffix}", "internal_member")
                self.add_membership(account_id, org, "org_member")
                return account_id, "internal"
            if role_label == "team_admin":
                account_id = self._new_external_account(f"acct522-team-admin-{suffix}")
                self.add_membership(account_id, org, "org_member")
                self._add_team_admin(team, account_id)
                return account_id, "external"
            raise KeyError(role_label)

        return self._cached_account(("viewer", suffix, role_label), create)

    def _viewer_b(self, role_label: str) -> tuple[str, str]:
        org, team, suffix = ORG_B, TEAM_B, "b"

        def create() -> tuple[str, str]:
            if role_label == "org_admin":
                account_id = self._new_external_account(f"acct522-org-admin-{suffix}")
                self.add_membership(account_id, org, "org_admin")
                return account_id, "external"
            if role_label == "org_member":
                account_id = self._new_external_account(f"acct522-org-member-{suffix}")
                self.add_membership(account_id, org, "org_member")
                return account_id, "external"
            if role_label == "internal_member":
                account_id = self._new_internal_account(f"acct522-internal-member-{suffix}", "internal_member")
                self.add_membership(account_id, org, "org_member")
                return account_id, "internal"
            if role_label == "team_admin":
                account_id = self._new_external_account(f"acct522-team-admin-{suffix}")
                self.add_membership(account_id, org, "org_member")
                self._add_team_admin(team, account_id)
                return account_id, "external"
            raise KeyError(role_label)

        return self._cached_account(("viewer", suffix, role_label), create)

    def _unrestricted(self, role_label: str) -> tuple[str, str]:
        if role_label == "platform_admin":
            return self.root_id, "internal"

        def create() -> tuple[str, str]:
            login = {"ops": "acct522-ops", "cost_admin": "acct522-cost", "internal_readonly": "acct522-readonly"}
            return self._new_internal_account(login[role_label], role_label), "internal"

        return self._cached_account(("unrestricted", role_label), create)

    def _fail_closed_cases(self):
        def no_binding_external() -> tuple[str, str]:
            return self._new_external_account("acct522-no-binding"), "external"

        def internal_no_binding() -> tuple[str, str]:
            return self._new_internal_account("acct522-internal-no-binding", "internal_member"), "internal"

        def admin_disabled_membership() -> tuple[str, str]:
            account_id = self._new_external_account("acct522-admin-disabled-member")
            self.perm.set_role(account_id, "org_admin", updated_by="test")
            self.add_membership(account_id, ORG_A, "org_admin", enabled=0)
            return account_id, "external"

        def admin_disabled_org() -> tuple[str, str]:
            account_id = self._new_external_account("acct522-admin-disabled-org")
            self.perm.set_role(account_id, "org_admin", updated_by="test")
            self.add_membership(account_id, ORG_OFF, "org_admin", enabled=1)
            return account_id, "external"

        def internal_disabled_org() -> tuple[str, str]:
            account_id = self._new_internal_account("acct522-internal-disabled-org", "internal_member")
            self.add_membership(account_id, ORG_OFF, "org_member", enabled=1)
            return account_id, "internal"

        return [
            ("no_binding_external", self._cached_account(("fail", "no_binding_external"), no_binding_external), "no_role"),
            (
                "internal_member_no_binding",
                self._cached_account(("fail", "internal_member_no_binding"), internal_no_binding),
                "no_binding",
            ),
            (
                "org_admin_membership_disabled",
                self._cached_account(("fail", "org_admin_membership_disabled"), admin_disabled_membership),
                "no_binding",
            ),
            (
                "org_admin_org_disabled",
                self._cached_account(("fail", "org_admin_org_disabled"), admin_disabled_org),
                "no_binding",
            ),
            (
                "internal_member_org_disabled",
                self._cached_account(("fail", "internal_member_org_disabled"), internal_disabled_org),
                "no_binding",
            ),
        ]

    def _restricted_a_viewers(self):
        return [(label, *self._viewer_a(label)) for label in ("org_admin", "org_member", "internal_member", "team_admin")]

    def _restricted_b_viewers(self):
        return [(label, *self._viewer_b(label)) for label in ("org_admin", "org_member", "internal_member", "team_admin")]

    def _unrestricted_accounts(self):
        return [
            (label, *self._unrestricted(label))
            for label in ("platform_admin", "ops", "cost_admin", "internal_readonly")
        ]

    def _assert_no_leak(self, test: unittest.TestCase, text: str, label: str, hidden_org: str, hidden_name: str) -> None:
        test.assertNotIn(hidden_org, text, f"{label} 不得出现范围外组织标识 {hidden_org}")
        test.assertNotIn(hidden_name, text, f"{label} 不得出现范围外组织名称 {hidden_name}")


class UserOrgAttributionReadTests(UserOrgAttributionBase):
    # ── AC-1：用户详情组织清单、名称、角色、启停与组织数 ────────────────────

    async def test_ac1_detail_restricted_roles_trim_organizations_and_count_matches_list(self) -> None:
        for label, account_id, kind in self._restricted_a_viewers():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                resp = await self.client.get(f"/api/users/{U_JIA}")
                self.assertEqual(resp.status_code, 200, (label, resp.text))
                body = resp.json()
                orgs = body["organizations"]
                self.assertEqual(len(orgs), 1, (label, orgs))
                row = orgs[0]
                self.assertEqual(
                    set(row),
                    {"user_id", "organization_id", "user_role", "enabled", "organization_name"},
                    label,
                )
                self.assertEqual(row["organization_id"], ORG_A, label)
                self.assertEqual(row["organization_name"], ORG_A_NAME, label)
                self.assertEqual(row["user_role"], "org_member", label)
                self.assertTrue(bool(row["enabled"]), label)
                # 组织数由清单长度派生，接口不新增计数字段
                self.assertEqual(len(orgs), 1, label)
                self.assertEqual(body["user"]["org_ids"], [ORG_A], label)
                self.assertEqual(len(body["user"]["org_ids"]), len(orgs), label)
                for forbidden in ("org_count", "organization_count", "org_total"):
                    self.assertNotIn(forbidden, body, label)
                    self.assertNotIn(forbidden, body["user"], label)
                self._assert_no_leak(self, resp.text, f"{label} 详情甲", ORG_B, ORG_B_NAME)
                self.assertNotIn("org_admin", json.dumps(orgs, ensure_ascii=False), label)

                # 只属于绑定组织的用户乙：只返回绑定组织
                resp_yi = await self.client.get(f"/api/users/{U_YI}")
                self.assertEqual(resp_yi.status_code, 200, (label, resp_yi.text))
                body_yi = resp_yi.json()
                self.assertEqual([o["organization_id"] for o in body_yi["organizations"]], [ORG_A], label)
                self.assertEqual(body_yi["user"]["org_ids"], [ORG_A], label)
                self._assert_no_leak(self, resp_yi.text, f"{label} 详情乙", ORG_B, ORG_B_NAME)

    async def test_ac1_unrestricted_roles_keep_all_orgs_and_user_without_orgs_empty(self) -> None:
        expected_jia = [
            {"organization_id": ORG_A, "organization_name": ORG_A_NAME, "user_role": "org_member"},
            {"organization_id": ORG_B, "organization_name": ORG_B_NAME, "user_role": "org_admin"},
        ]
        for label, account_id, kind in self._unrestricted_accounts():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                resp = await self.client.get(f"/api/users/{U_JIA}")
                self.assertEqual(resp.status_code, 200, (label, resp.text))
                body = resp.json()
                self.assertEqual(
                    [
                        {
                            "organization_id": o["organization_id"],
                            "organization_name": o["organization_name"],
                            "user_role": o["user_role"],
                        }
                        for o in body["organizations"]
                    ],
                    expected_jia,
                    label,
                )
                self.assertEqual(body["user"]["org_ids"], [ORG_A, ORG_B], label)
                self.assertEqual(len(body["organizations"]), 2, label)

                resp_yi = await self.client.get(f"/api/users/{U_YI}")
                self.assertEqual(resp_yi.status_code, 200, (label, resp_yi.text))
                self.assertEqual([o["organization_id"] for o in resp_yi.json()["organizations"]], [ORG_A], label)

                # 无组织用户丙：空组织清单与组织数 0
                resp_bing = await self.client.get(f"/api/users/{U_BING}")
                self.assertEqual(resp_bing.status_code, 200, (label, resp_bing.text))
                body_bing = resp_bing.json()
                self.assertEqual(body_bing["organizations"], [], label)
                self.assertEqual(body_bing["user"]["org_ids"], [], label)
                self.assertEqual(len(body_bing["organizations"]), 0, label)

    async def test_ac1_restricted_user_without_org_or_cross_scope_same_404_as_missing(self) -> None:
        for label, account_id, kind in self._restricted_a_viewers():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                bing = await self.client.get(f"/api/users/{U_BING}")
                ghost = await self.client.get(f"/api/users/{U_GHOST}")
                cross = await self.client.get(f"/api/users/{U_ONLY_B}")
                for resp in (bing, ghost, cross):
                    self.assertEqual(resp.status_code, 404, (label, resp.text))
                    self.assertEqual(resp.json(), {"error": "user_not_found"}, label)
                self.assertEqual(bing.text, ghost.text, f"{label} 受限角色打开丙与不存在用户响应必须一致")
                self.assertEqual(cross.text, ghost.text, f"{label} 跨范围用户与不存在用户响应必须一致")
                self.assertNotIn(U_BING, bing.text, label)

    async def test_ac1_org_name_null_when_optional_column_missing(self) -> None:
        admin_a, admin_a_kind = self._viewer_a("org_admin")
        copy_db = Path(self.tmp.name) / "keys-522-no-org-name.db"
        shutil.copyfile(self.keys, copy_db)
        conn = sqlite3.connect(copy_db)
        conn.execute("ALTER TABLE organizations DROP COLUMN name")
        conn.commit()
        conn.close()

        with mock.patch.object(main, "KEYS_DB", str(copy_db)):
            self.use_account(admin_a, admin_a_kind)
            resp = await self.client.get(f"/api/users/{U_JIA}")
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertEqual([o["organization_id"] for o in body["organizations"]], [ORG_A])
            self.assertIn("organization_name", body["organizations"][0])
            self.assertIsNone(body["organizations"][0]["organization_name"])
            self._assert_no_leak(self, resp.text, "缺 name 列受限详情", ORG_B, ORG_B_NAME)

            self.use_account(self.root_id, "internal")
            resp_root = await self.client.get(f"/api/users/{U_JIA}")
            self.assertEqual(resp_root.status_code, 200, resp_root.text)
            body_root = resp_root.json()
            self.assertEqual([o["organization_id"] for o in body_root["organizations"]], [ORG_A, ORG_B])
            for org in body_root["organizations"]:
                self.assertIsNone(org["organization_name"])

    async def test_ac1_add_org_options_only_visible_enabled_orgs(self) -> None:
        for label, account_id, kind in self._restricted_a_viewers():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                resp = await self.client.get("/api/organizations")
                self.assertEqual(resp.status_code, 200, (label, resp.text))
                body = resp.json()
                self.assertEqual([o["id"] for o in body["organizations"]], [ORG_A], label)
                self.assertTrue(bool(body["organizations"][0]["enabled"]), label)
                self._assert_no_leak(self, resp.text, f"{label} 组织选项", ORG_B, ORG_B_NAME)

        self.use_account(self.root_id, "internal")
        resp_root = await self.client.get("/api/organizations")
        self.assertEqual(resp_root.status_code, 200, resp_root.text)
        by_id = {o["id"]: o for o in resp_root.json()["organizations"]}
        self.assertEqual(set(by_id), {ORG_A, ORG_B, ORG_OFF})
        self.assertFalse(bool(by_id[ORG_OFF]["enabled"]))

    # ── AC-2：用户目录组织归属与按组织筛选同口径 ────────────────────────────

    async def test_ac2_list_restricted_viewer_a_trims_org_ids_and_filters_visible_scope(self) -> None:
        for label, account_id, kind in self._restricted_a_viewers():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                resp = await self.client.get("/api/users")
                self.assertEqual(resp.status_code, 200, (label, resp.text))
                body = resp.json()
                by_id = {row["id"]: row for row in body["users"]}
                self.assertEqual(set(by_id), {U_JIA, U_YI}, label)
                for row in body["users"]:
                    self.assertEqual(row["org_ids"], [ORG_A], (label, row["id"]))
                    self.assertTrue(row["org_ids"], (label, row["id"]))
                self._assert_no_leak(self, resp.text, f"{label} 目录", ORG_B, ORG_B_NAME)

                in_scope = await self.client.get("/api/users?" + urlencode({"org": ORG_A}))
                self.assertEqual(in_scope.status_code, 200, (label, in_scope.text))
                self.assertEqual(
                    [row["id"] for row in in_scope.json()["users"]], sorted([U_JIA, U_YI]), label
                )
                for row in in_scope.json()["users"]:
                    self.assertEqual(row["org_ids"], [ORG_A], label)

                out_of_scope = await self.client.get("/api/users?" + urlencode({"org": ORG_B}))
                self.assertEqual(out_of_scope.status_code, 200, (label, out_of_scope.text))
                out_body = out_of_scope.json()
                self.assertEqual(out_body["users"], [], label)
                self.assertEqual(set(out_body), {"sampled_at", "users"}, label)
                self.assertNotIn("error", out_body, label)
                self._assert_no_leak(self, out_of_scope.text, f"{label} 范围外筛选", ORG_B, ORG_B_NAME)

                ghost = await self.client.get("/api/users?" + urlencode({"org": ORG_GHOST}))
                self.assertEqual(ghost.status_code, 200, (label, ghost.text))
                self.assertEqual(ghost.json()["users"], [], label)
                self.assertEqual(
                    {k: v for k, v in out_body.items() if k != "sampled_at"},
                    {k: v for k, v in ghost.json().items() if k != "sampled_at"},
                    f"{label} 范围外组织与不存在组织筛选结果必须一致且不报错",
                )

                # 组合关键词也不能用范围外组织命中跨组织用户
                side_channel = await self.client.get(
                    "/api/users?" + urlencode({"org": ORG_B, "q": "jia"})
                )
                self.assertEqual(side_channel.status_code, 200, (label, side_channel.text))
                self.assertEqual(side_channel.json()["users"], [], label)

                # org 空串忽略：等同于不传 org，但仍按可见范围裁剪 org_ids
                empty_filter = await self.client.get("/api/users?" + urlencode({"org": ""}))
                self.assertEqual(empty_filter.status_code, 200, (label, empty_filter.text))
                self.assertEqual(
                    [row["id"] for row in empty_filter.json()["users"]],
                    [row["id"] for row in body["users"]],
                    label,
                )
                for row in empty_filter.json()["users"]:
                    self.assertEqual(row["org_ids"], [ORG_A], label)

    async def test_ac2_list_restricted_viewer_b_trims_org_ids_and_filters_visible_scope(self) -> None:
        for label, account_id, kind in self._restricted_b_viewers():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                resp = await self.client.get("/api/users")
                self.assertEqual(resp.status_code, 200, (label, resp.text))
                by_id = {row["id"]: row for row in resp.json()["users"]}
                self.assertEqual(set(by_id), {U_JIA, U_ONLY_B}, label)
                for row in resp.json()["users"]:
                    self.assertEqual(row["org_ids"], [ORG_B], (label, row["id"]))
                self._assert_no_leak(self, resp.text, f"{label} 目录", ORG_A, ORG_A_NAME)

                in_scope = await self.client.get("/api/users?" + urlencode({"org": ORG_B}))
                self.assertEqual(in_scope.status_code, 200, (label, in_scope.text))
                self.assertEqual(
                    [row["id"] for row in in_scope.json()["users"]], sorted([U_JIA, U_ONLY_B]), label
                )

                out_of_scope = await self.client.get("/api/users?" + urlencode({"org": ORG_A}))
                self.assertEqual(out_of_scope.status_code, 200, (label, out_of_scope.text))
                self.assertEqual(out_of_scope.json()["users"], [], label)
                self.assertNotIn("error", out_of_scope.json(), label)
                self._assert_no_leak(self, out_of_scope.text, f"{label} 范围外筛选", ORG_A, ORG_A_NAME)

                ghost = await self.client.get("/api/users?" + urlencode({"org": ORG_GHOST}))
                self.assertEqual(ghost.status_code, 200, (label, ghost.text))
                self.assertEqual(ghost.json()["users"], [], label)
                self.assertEqual(
                    {k: v for k, v in out_of_scope.json().items() if k != "sampled_at"},
                    {k: v for k, v in ghost.json().items() if k != "sampled_at"},
                    label,
                )

                empty_filter = await self.client.get("/api/users?" + urlencode({"org": ""}))
                self.assertEqual(empty_filter.status_code, 200, (label, empty_filter.text))
                self.assertEqual(
                    [row["id"] for row in empty_filter.json()["users"]],
                    [row["id"] for row in resp.json()["users"]],
                    label,
                )
                for row in empty_filter.json()["users"]:
                    self.assertEqual(row["org_ids"], [ORG_B], label)

    async def test_ac2_list_restricted_org_filter_out_of_scope_same_as_missing_org(self) -> None:
        groups = [
            ("viewer_a", self._restricted_a_viewers(), ORG_B),
            ("viewer_b", self._restricted_b_viewers(), ORG_A),
        ]
        for group_label, viewers, out_org in groups:
            for label, account_id, kind in viewers:
                with self.subTest(viewer=group_label, role=label):
                    self.use_account(account_id, kind)
                    for params in ({"org": out_org}, {"org": ORG_GHOST}, {"org": out_org, "q": "jia"}):
                        resp = await self.client.get("/api/users?" + urlencode(params))
                        self.assertEqual(resp.status_code, 200, (group_label, label, params, resp.text))
                        body = resp.json()
                        self.assertEqual(body["users"], [], (group_label, label, params))
                        self.assertNotIn("error", body, (group_label, label, params))
                        self._assert_no_leak(
                            self,
                            resp.text,
                            f"{group_label}/{label} 筛选 {params}",
                            out_org,
                            ORG_B_NAME if out_org == ORG_B else ORG_A_NAME,
                        )

                    out_resp = await self.client.get("/api/users?" + urlencode({"org": out_org}))
                    ghost_resp = await self.client.get("/api/users?" + urlencode({"org": ORG_GHOST}))
                    self.assertEqual(out_resp.status_code, 200, (group_label, label, out_resp.text))
                    self.assertEqual(ghost_resp.status_code, 200, (group_label, label, ghost_resp.text))
                    self.assertEqual(
                        {k: v for k, v in out_resp.json().items() if k != "sampled_at"},
                        {k: v for k, v in ghost_resp.json().items() if k != "sampled_at"},
                        f"{group_label}/{label} 范围外组织与不存在组织筛选结果必须一致且不报错",
                    )

    async def test_ac2_list_unrestricted_keeps_raw_org_ids_and_filters(self) -> None:
        for label, account_id, kind in self._unrestricted_accounts():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                resp = await self.client.get("/api/users")
                self.assertEqual(resp.status_code, 200, (label, resp.text))
                body = resp.json()
                by_id = {row["id"]: row for row in body["users"]}
                self.assertEqual(set(by_id), {U_JIA, U_YI, U_BING, U_ONLY_B}, label)
                self.assertEqual(by_id[U_JIA]["org_ids"], [ORG_A, ORG_B], label)
                self.assertEqual(by_id[U_YI]["org_ids"], [ORG_A], label)
                self.assertEqual(by_id[U_ONLY_B]["org_ids"], [ORG_B], label)
                self.assertEqual(by_id[U_BING]["org_ids"], [], label)

                for org_id, expected in (
                    (ORG_A, {U_JIA, U_YI}),
                    (ORG_B, {U_JIA, U_ONLY_B}),
                ):
                    filtered = await self.client.get("/api/users?" + urlencode({"org": org_id}))
                    self.assertEqual(filtered.status_code, 200, (label, org_id, filtered.text))
                    self.assertEqual({r["id"] for r in filtered.json()["users"]}, expected, (label, org_id))

                ghost = await self.client.get("/api/users?" + urlencode({"org": ORG_GHOST}))
                self.assertEqual(ghost.status_code, 200, (label, ghost.text))
                self.assertEqual(ghost.json()["users"], [], label)

                empty_filter = await self.client.get("/api/users?" + urlencode({"org": ""}))
                self.assertEqual(empty_filter.status_code, 200, (label, empty_filter.text))
                self.assertEqual(
                    [r["id"] for r in empty_filter.json()["users"]],
                    [r["id"] for r in body["users"]],
                    label,
                )

    async def test_ac2_chat_list_users_unrestricted_unchanged_and_restricted_denied(self) -> None:
        self.use_account(self.root_id, "internal")
        page = await self.client.get("/api/users")
        self.assertEqual(page.status_code, 200, page.text)
        self.assertTrue(page.json()["users"])

        for params in (
            {},
            {"org": ORG_A},
            {"org": ORG_B},
            {"org": ORG_GHOST},
            {"org": ""},
            {"org": ORG_A, "status": "active"},
        ):
            query = ("?" + urlencode({k: v for k, v in params.items() if v != ""})) if any(params.values()) else ""
            page_resp = await self.client.get("/api/users" + query)
            self.assertEqual(page_resp.status_code, 200, (params, page_resp.text))
            tool = chat_tools.tool_list_users(params)
            self.assertTrue(tool["ok"], (params, tool))
            self.assertEqual(tool["total"], len(tool["users"]), params)
            self.assertEqual(
                [row["id"] for row in tool["users"]],
                [row["id"] for row in page_resp.json()["users"]],
                params,
            )
            for chat_row, page_row in zip(tool["users"], page_resp.json()["users"]):
                self.assertEqual(chat_row["org_ids"], page_row["org_ids"], (params, chat_row["id"]))

        raw_tool = chat_tools.tool_list_users({})
        jia = next(row for row in raw_tool["users"] if row["id"] == U_JIA)
        self.assertEqual(jia["org_ids"], [ORG_A, ORG_B], "对话 list_users 保持原始组织归属")
        blocks, _ = chat_a2ui.blocks_for_tool("list_users", raw_tool, "t")
        rendered = json.dumps(blocks, ensure_ascii=False)
        self.assertIn(ORG_A + "、" + ORG_B, rendered, "A2UI list_users 表格保持原始组织展示")

        for role in ("org_admin", "org_member", "internal_member"):
            denied = chat_routes.run_tool("list_users", {}, role=role)
            self.assertFalse(denied["ok"], (role, denied))
            self.assertIn("权限", denied["error"], (role, denied))
            self.assertFalse(denied.get("users"), (role, denied))

        for label, account_id, kind in self._restricted_a_viewers():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 403, (label, info.text))
                self.assertEqual(info.json().get("error"), "forbidden", label)
                self.assertEqual(info.json().get("action"), "chat.use", label)
                self.assertNotIn("list_users", info.text, label)
                self.assertNotIn(SENTINEL_JIA_DISPLAY, info.text, label)

        # 权限矩阵不变
        self.assertTrue(auth_permissions.evaluate("org_admin", "user.read", bound=True).allowed)
        self.assertFalse(auth_permissions.evaluate("org_admin", "user.write", bound=True).allowed)
        self.assertTrue(auth_permissions.evaluate("org_member", "team.write", bound=True).allowed)
        self.assertFalse(auth_permissions.evaluate("internal_member", "team.write", bound=True).allowed)
        for role in ("org_admin", "org_member", "internal_member"):
            self.assertFalse(auth_permissions.evaluate(role, "chat.use").allowed, role)
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(auth_permissions.evaluate(role, "chat.use").allowed, role)

    # ── AC-3：按各自绑定组织裁剪、用户可见性不变 ────────────────────────────

    async def test_ac3_bound_roles_trim_orgs_by_each_binding_org_and_visibility(self) -> None:
        for label, account_id, kind in self._restricted_b_viewers():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                resp = await self.client.get(f"/api/users/{U_JIA}")
                self.assertEqual(resp.status_code, 200, (label, resp.text))
                body = resp.json()
                orgs = body["organizations"]
                self.assertEqual([o["organization_id"] for o in orgs], [ORG_B], label)
                self.assertEqual(orgs[0]["organization_name"], ORG_B_NAME, label)
                self.assertEqual(orgs[0]["user_role"], "org_admin", label)
                self.assertTrue(bool(orgs[0]["enabled"]), label)
                self.assertEqual(body["user"]["org_ids"], [ORG_B], label)
                self._assert_no_leak(self, resp.text, f"{label} 详情甲", ORG_A, ORG_A_NAME)

                # 用户可见性规则不变：范围外用户与无组织用户、不存在用户同为 404 同响应
                for uid in (U_YI, U_BING, U_GHOST):
                    missing = await self.client.get(f"/api/users/{uid}")
                    self.assertEqual(missing.status_code, 404, (label, uid, missing.text))
                    self.assertEqual(missing.json(), {"error": "user_not_found"}, (label, uid))

                listing = await self.client.get("/api/users")
                self.assertEqual(listing.status_code, 200, (label, listing.text))
                by_id = {row["id"]: row for row in listing.json()["users"]}
                self.assertEqual(set(by_id), {U_JIA, U_ONLY_B}, label)
                for row in listing.json()["users"]:
                    self.assertEqual(row["org_ids"], [ORG_B], (label, row["id"]))
                self._assert_no_leak(self, listing.text, f"{label} 目录", ORG_A, ORG_A_NAME)

    async def test_ac3_fail_closed_no_binding_disabled_membership_or_all_orgs_disabled(self) -> None:
        cases = [
            (label, *account, expected_reason)
            for label, account, expected_reason in self._fail_closed_cases()
        ]
        secrets = (
            SENTINEL_JIA_DISPLAY,
            SENTINEL_YI_DISPLAY,
            SENTINEL_BING_DISPLAY,
            SENTINEL_ONLY_B_DISPLAY,
            ORG_A_NAME,
            ORG_B_NAME,
            ORG_OFF_NAME,
        )
        for label, account_id, kind, expected_reason in cases:
            with self.subTest(account=label):
                self.use_account(account_id, kind)
                for path in ("/api/users", f"/api/users/{U_JIA}", "/api/users?org=" + ORG_A):
                    resp = await self.client.get(path)
                    self.assertEqual(resp.status_code, 403, (label, path, resp.text))
                    body = resp.json()
                    self.assertEqual(body.get("error"), "forbidden", (label, path))
                    self.assertEqual(body.get("action"), "user.read", (label, path))
                    self.assertEqual(body.get("reason"), expected_reason, (label, path))
                    for key in ("users", "user", "organizations", "timeline"):
                        self.assertNotIn(key, body, (label, path))
                    for secret in secrets:
                        self.assertNotIn(secret, resp.text, (label, path, secret))
                    for uid in (U_JIA, U_YI, U_BING, U_ONLY_B):
                        self.assertNotIn(uid, resp.text, (label, path, uid))

    # ── AC-1/AC-3：写入口与跨范围直接提交被拒零变化 ──────────────────────────

    async def test_ac3_org_member_write_rejected_cross_scope_and_non_admin_roles_zero_change(self) -> None:
        cross_upsert = {
            "op": "org.member.upsert",
            "user_id": U_JIA,
            "organization_id": ORG_B,
            "user_role": "org_member",
            "enabled": True,
        }
        cross_remove = {"op": "org.member.remove", "user_id": U_JIA, "organization_id": ORG_B}
        ghost_upsert = {**cross_upsert, "organization_id": ORG_GHOST}

        async def fail_gateway(*args, **kwargs):
            del args, kwargs
            raise AssertionError("范围内/越权被拒的组织成员写不得调用网关")

        admin_a, admin_a_kind = self._viewer_a("org_admin")
        org_member_a, org_member_a_kind = self._viewer_a("org_member")
        team_admin_a, team_admin_a_kind = self._viewer_a("team_admin")
        internal_member_a, internal_member_a_kind = self._viewer_a("internal_member")
        before = self._db_snapshot(self.keys)

        with mock.patch.object(main, "_run_admin", new=mock.AsyncMock(side_effect=fail_gateway)) as run_admin:
            # 绑定组织甲的组织管理员直接提交范围外组织成员写：403 且零变化、不泄露存在性
            self.use_account(admin_a, admin_a_kind)
            for op in (cross_upsert, cross_remove):
                planned = await self.client.post("/api/change/plan", json={"ops": [op]})
                self.assertEqual(planned.status_code, 403, planned.text)
                body = planned.json()
                self.assertEqual(body.get("error"), "forbidden")
                self.assertEqual(body.get("reason"), "out_of_scope")
                self._assert_no_leak(self, planned.text, "范围外写拒绝", ORG_B, ORG_B_NAME)

            out_resp = await self.client.post("/api/change/plan", json={"ops": [cross_upsert]})
            ghost_resp = await self.client.post("/api/change/plan", json={"ops": [ghost_upsert]})
            self.assertEqual(out_resp.status_code, 403, out_resp.text)
            self.assertEqual(ghost_resp.status_code, 403, ghost_resp.text)
            self.assertEqual(out_resp.json(), ghost_resp.json(), "范围外组织与不存在组织写拒绝响应必须一致")

            # 绕过预览直接持令牌应用：仍在执行前被既有守卫拒绝，零变化
            token = "tok-522-cross-org"
            main._plans[token] = {
                "doc": {"ops": [cross_upsert]},
                "used": False,
                "expires_at": float("inf"),
            }
            try:
                applied = await self.client.post("/api/change/apply", json={"change_token": token})
            finally:
                main._plans.pop(token, None)
            self.assertEqual(applied.status_code, 403, applied.text)
            self.assertEqual(applied.json().get("error"), "forbidden")
            self.assertEqual(applied.json().get("reason"), "out_of_scope")
            self._assert_no_leak(self, applied.text, "范围外应用拒绝", ORG_B, ORG_B_NAME)

            # 组织普通成员、团队管理员、内部成员对绑定组织与范围外组织都无组织成员写权限
            own_upsert = {**cross_upsert, "organization_id": ORG_A}
            role_cases = [
                ("org_member_own", org_member_a, org_member_a_kind, own_upsert, "out_of_scope"),
                ("org_member_cross", org_member_a, org_member_a_kind, cross_upsert, "out_of_scope"),
                ("team_admin_own", team_admin_a, team_admin_a_kind, own_upsert, "out_of_scope"),
                ("team_admin_cross", team_admin_a, team_admin_a_kind, cross_upsert, "out_of_scope"),
                ("internal_member_own", internal_member_a, internal_member_a_kind, own_upsert, "forbidden"),
                ("internal_member_cross", internal_member_a, internal_member_a_kind, cross_upsert, "forbidden"),
            ]
            for label, account_id, kind, op, expected_reason in role_cases:
                with self.subTest(case=label):
                    self.use_account(account_id, kind)
                    resp = await self.client.post("/api/change/plan", json={"ops": [op]})
                    self.assertEqual(resp.status_code, 403, (label, resp.text))
                    body = resp.json()
                    self.assertEqual(body.get("error"), "forbidden", label)
                    self.assertEqual(body.get("reason"), expected_reason, (label, body))
                    self.assertNotIn(ORG_A_NAME, resp.text, label)
                    self.assertNotIn(ORG_B_NAME, resp.text, label)

            # 组织成员持令牌直接应用本组织成员写同样被拒
            self.use_account(org_member_a, org_member_a_kind)
            token_member = "tok-522-org-member-own"
            main._plans[token_member] = {
                "doc": {"ops": [own_upsert]},
                "used": False,
                "expires_at": float("inf"),
            }
            try:
                applied_member = await self.client.post(
                    "/api/change/apply", json={"change_token": token_member}
                )
            finally:
                main._plans.pop(token_member, None)
            self.assertEqual(applied_member.status_code, 403, applied_member.text)
            self.assertEqual(applied_member.json().get("error"), "forbidden")
            self.assertEqual(applied_member.json().get("reason"), "out_of_scope")

            run_admin.assert_not_called()

        self.assertEqual(self._db_snapshot(self.keys), before, "被拒写操作前后身份库必须零变化")


if __name__ == "__main__":
    unittest.main()
