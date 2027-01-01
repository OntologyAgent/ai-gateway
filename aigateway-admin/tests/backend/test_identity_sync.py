"""账号 / 绑定 → 身份库 users / organization_memberships 同步单测（模块 + 路由）。"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import identity_sync
from server.auth import password_reset as password_reset_routes
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from tests.backend.confirm_fixture import confirm_headers

PASSWORD = "StrongPassw0rd!"


def _create_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            enabled INTEGER NOT NULL, name TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            login_name TEXT, display_name TEXT, password_hash TEXT,
            enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active',
            must_change_password INTEGER NOT NULL DEFAULT 0, user_role TEXT,
            budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, last_login_at TEXT,
            name TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, spend_micros INTEGER NOT NULL DEFAULT 0,
            budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT,
            PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
            key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL,
            user_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("INSERT INTO organizations VALUES ('o1','t1','internal',1,'研发')")
    conn.execute("INSERT INTO organizations VALUES ('o2','t1','internal',1,'外部')")
    conn.commit()
    conn.close()


class IdentitySyncModuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.keys = Path(self.tmp.name) / "keys.db"
        _create_keys_db(self.keys)

    def tearDown(self):
        self.tmp.cleanup()

    def _account(self, **overrides):
        base = {
            "id": "u-abc123",
            "kind": "external",
            "login_name": "alice",
            "display_name": "Alice",
            "status": "invited",
        }
        base.update(overrides)
        return base

    def test_ensure_user_creates_and_updates_preserving_tenant_and_kind(self):
        self.assertTrue(identity_sync.ensure_user(str(self.keys), self._account()))
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM users WHERE id='u-abc123'").fetchone()
        self.assertEqual(row["tenant_id"], "t1")
        self.assertEqual(row["kind"], "external")
        self.assertEqual(row["login_name"], "alice")
        self.assertEqual(row["display_name"], "Alice")
        self.assertEqual(row["name"], "Alice")
        self.assertEqual(row["enabled"], 0)
        self.assertEqual(row["status"], "invited")
        conn.close()

        self.assertTrue(
            identity_sync.ensure_user(
                str(self.keys),
                self._account(status="active", display_name="Alice New"),
            )
        )
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM users").fetchall()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["tenant_id"], "t1")
        self.assertEqual(row["kind"], "external")
        self.assertEqual(row["display_name"], "Alice New")
        self.assertEqual(row["enabled"], 1)
        self.assertEqual(row["status"], "active")
        conn.close()

    def test_account_disable_cascades_keys_but_keeps_service_accounts(self):
        self.assertTrue(
            identity_sync.ensure_user(str(self.keys), self._account(status="active"))
        )
        conn = sqlite3.connect(self.keys)
        rows = [
            ("k-user", "u-abc123", 0),
            ("k-sa", None, 1),
            ("k-other", "u-other", 0),
        ]
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account) VALUES ('k-sa','t1','h-sa',1,NULL,1)"
        )
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account) VALUES ('k-user','t1','h-user',1,'u-abc123',0)"
        )
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account) VALUES ('k-other','t1','h-other',1,'u-other',0)"
        )
        conn.commit()
        conn.close()

        self.assertTrue(
            identity_sync.sync_account_status(
                str(self.keys), self._account(status="disabled")
            )
        )
        conn = sqlite3.connect(self.keys)
        self.assertEqual(
            conn.execute("SELECT enabled, status FROM users WHERE id='u-abc123'").fetchone(),
            (0, "disabled"),
        )
        enabled = dict(conn.execute("SELECT id, enabled FROM virtual_keys").fetchall())
        self.assertEqual(enabled, {"k-user": 0, "k-sa": 1, "k-other": 1})
        conn.close()

        # 重新启用账号：用户状态恢复，但密钥不自动恢复
        self.assertTrue(
            identity_sync.sync_account_status(str(self.keys), self._account(status="active"))
        )
        conn = sqlite3.connect(self.keys)
        self.assertEqual(
            conn.execute("SELECT enabled, status FROM users WHERE id='u-abc123'").fetchone(),
            (1, "active"),
        )
        self.assertEqual(
            conn.execute("SELECT enabled FROM virtual_keys WHERE id='k-user'").fetchone()[0], 0
        )
        conn.close()

    def test_binding_maps_to_membership_and_remove_deletes_target_only(self):
        account = self._account(status="active")
        self.assertTrue(identity_sync.set_binding(str(self.keys), account, "o1", "org_admin"))
        identity_sync.set_binding(str(self.keys), account, "o2", "org_member")
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE organization_memberships SET user_role='org_member' WHERE user_id='u-abc123' AND organization_id='o1'"
        )
        conn.commit()
        conn.close()
        self.assertTrue(identity_sync.set_binding(str(self.keys), account, "o1", "org_member"))
        conn = sqlite3.connect(self.keys)
        roles = dict(
            conn.execute(
                "SELECT organization_id, user_role FROM organization_memberships WHERE user_id='u-abc123'"
            ).fetchall()
        )
        self.assertEqual(roles, {"o1": "org_member", "o2": "org_member"})
        conn.close()

        self.assertTrue(identity_sync.remove_binding(str(self.keys), "u-abc123", "o1"))
        conn = sqlite3.connect(self.keys)
        orgs = [
            row[0]
            for row in conn.execute(
                "SELECT organization_id FROM organization_memberships WHERE user_id='u-abc123'"
            ).fetchall()
        ]
        self.assertEqual(orgs, ["o2"])
        conn.close()

    def test_missing_store_or_old_schema_is_skipped(self):
        missing = Path(self.tmp.name) / "nope.db"
        self.assertFalse(identity_sync.ensure_user(str(missing), self._account()))
        old = Path(self.tmp.name) / "old.db"
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT)")
        conn.commit()
        conn.close()
        self.assertFalse(identity_sync.ensure_user(str(old), self._account()))
        self.assertFalse(identity_sync.set_binding(str(old), self._account(), "o1", "org_admin"))
        self.assertFalse(identity_sync.remove_binding(str(old), "u-abc123", "o1"))


class IdentitySyncBackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.keys = root / "keys.db"
        _create_keys_db(self.keys)
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        root_acc, inv = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(inv["token"], PASSWORD)
        self.root_id = root_acc["id"]
        ext, inv = self.store.create_account("ext", "external", "外部", created_by=self.root_id)
        self.store.accept_invite(inv["token"], PASSWORD)
        self.ext_id = ext["id"]
        dis, inv = self.store.create_account("dis", "internal", "停用", created_by=self.root_id)
        self.store.accept_invite(inv["token"], PASSWORD)
        self.store.set_account_status(dis["id"], False)
        self.dis_id = dis["id"]
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO admin_account_bindings (account_id, org_id, scope_kind, project_ids_json, role, created_by, created_at, updated_at) "
            "VALUES (?, 'o1', 'org', '[]', 'org_admin', 'test', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z')",
            (self.ext_id,),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _user_rows(self):
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        rows = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM users").fetchall()}
        conn.close()
        return rows

    def test_plan_does_not_write_and_apply_backfills_accounts_and_bindings(self):
        plan = identity_sync.backfill(str(self.admin), str(self.keys), apply=False)
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["mode"], "plan")
        self.assertEqual(
            {entry["account_id"]: entry["action"] for entry in plan["accounts"]},
            {self.root_id: "create", self.ext_id: "create", self.dis_id: "create"},
        )
        self.assertEqual(plan["bindings"][0]["action"], "create")
        self.assertEqual(self._user_rows(), {}, "预览不写身份库")

        applied = identity_sync.backfill(str(self.admin), str(self.keys), apply=True)
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["applied"], {"accounts": 3, "bindings": 1})
        users = self._user_rows()
        self.assertEqual(set(users), {self.root_id, self.ext_id, self.dis_id})
        self.assertEqual(users[self.root_id]["status"], "active")
        self.assertEqual(users[self.root_id]["enabled"], 1)
        self.assertEqual(users[self.dis_id]["status"], "disabled")
        self.assertEqual(users[self.dis_id]["enabled"], 0)
        conn = sqlite3.connect(self.keys)
        self.assertEqual(
            conn.execute(
                "SELECT user_role, enabled FROM organization_memberships WHERE user_id=? AND organization_id='o1'",
                (self.ext_id,),
            ).fetchone(),
            ("org_admin", 1),
        )
        conn.close()

        again = identity_sync.backfill(str(self.admin), str(self.keys), apply=True)
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["applied"], {"accounts": 0, "bindings": 0})
        self.assertTrue(all(entry["action"] == "unchanged" for entry in again["accounts"]))
        self.assertEqual(again["bindings"][0]["action"], "unchanged")

    def test_invalid_binding_blocks_apply_and_missing_keys_db_fails_closed(self):
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "UPDATE admin_account_bindings SET org_id='nope' WHERE account_id=?", (self.ext_id,)
        )
        conn.commit()
        conn.close()
        report = identity_sync.backfill(str(self.admin), str(self.keys), apply=True)
        self.assertFalse(report["ok"])
        self.assertTrue(any("组织不存在" in error for error in report["errors"]), report)
        self.assertEqual(self._user_rows(), {}, "有错误时整体不写")

        missing = identity_sync.backfill(str(self.admin), str(Path(self.tmp.name) / "nope.db"))
        self.assertFalse(missing["ok"])
        self.assertTrue(any("身份库不存在" in error for error in missing["errors"]), missing)


class IdentitySyncRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.keys = root / "keys.db"
        _create_keys_db(self.keys)
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root_acc, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "REGISTRY_DB", str(root / "reg.db")),
            mock.patch.object(main, "USAGE_DB", str(root / "usage.db")),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(password_reset_routes, "_FORGOT_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )
        login = await self.client.post(
            "/api/auth/login", json={"username": "root", "password": PASSWORD}
        )
        self.assertEqual(login.status_code, 200, login.text)

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def test_account_lifecycle_and_binding_sync_to_identity_store(self):
        create_body = {"login_name": "ext-sync", "display_name": "外部同步", "kind": "external", "invite": True}
        created = await self.client.post(
            "/api/auth/accounts",
            json=create_body,
            headers=await confirm_headers(self.client, "account_create", "ext-sync", create_body),
        )
        self.assertEqual(created.status_code, 200, created.text)
        account_id = created.json()["account"]["id"]
        token = created.json()["invite"]["token"]

        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM users WHERE id=?", (account_id,)).fetchone()
        self.assertIsNotNone(row, "创建账号应镜像 users 行")
        self.assertEqual(row["login_name"], "ext-sync")
        self.assertEqual(row["enabled"], 0)
        self.assertEqual(row["status"], "invited")
        conn.close()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as invitee:
            accepted = await invitee.post(
                "/api/auth/invite/accept", json={"token": token, "password": "ExtStrongPass1!"}
            )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        conn = sqlite3.connect(self.keys)
        self.assertEqual(
            conn.execute("SELECT enabled, status FROM users WHERE id=?", (account_id,)).fetchone(),
            (1, "active"),
        )
        conn.close()

        # 组织成员关系不再通过旧绑定接口写入（由 admin_apply org.member.* 维护）
        bound = await self.client.post(
            f"/api/auth/accounts/{account_id}/binding",
            json={"org_id": "o1", "role": "org_admin", "scope_kind": "org"},
        )
        self.assertIn(bound.status_code, (403, 404))
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?, 'o1', 'org_admin', 1)",
            (account_id,),
        )
        # #139 起停用登录账号会拦最后一名启用组织管理员：补一名启用管理员，继续验证同步与密钥级联。
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('u-co-admin','t1','internal','co-admin','Co Admin',1,'active')"
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u-co-admin','o1','org_admin',1)"
        )
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account) "
            "VALUES ('k-ext','t1','h-ext',1,?,0)",
            (account_id,),
        )
        conn.commit()
        conn.close()

        disabled = await self.client.post(
            f"/api/auth/accounts/{account_id}/disable",
            headers=await confirm_headers(self.client, "account_disable", account_id, {}),
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        conn = sqlite3.connect(self.keys)
        self.assertEqual(
            conn.execute("SELECT enabled, status FROM users WHERE id=?", (account_id,)).fetchone(),
            (0, "disabled"),
        )
        self.assertEqual(
            conn.execute("SELECT enabled FROM virtual_keys WHERE id='k-ext'").fetchone()[0], 0
        )
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.execute("DELETE FROM organization_memberships WHERE user_id=?", (account_id,))
        conn.commit()
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM organization_memberships WHERE user_id=?", (account_id,)
            ).fetchone()[0],
            0,
        )
        conn.close()


if __name__ == "__main__":
    unittest.main()
