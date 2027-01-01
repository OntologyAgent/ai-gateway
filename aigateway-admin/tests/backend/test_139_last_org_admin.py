"""议题 #139：管理组织成员关系并保护最后一名组织管理员（管理面最后管理员保护与账号路径）。

对应 docs/test/139-组织成员管理与最后管理员保护.md（AC-3、AC-4）。
只改测试与测试夹具，不改产品运行代码；口令与库内容都是明显的测试哨兵。

覆盖：
- identity_sync 直接写身份库入口（ensure_user / sync_account_status / remove_binding / set_binding）
  在同一事务内复查最后启用组织管理员：冲突回滚并抛出可识别冲突；未配置/缺表按无成员关系；
  身份库存在但读取失败失败关闭。
- 停用登录账号（POST /api/auth/accounts/{id}/disable）冲突返回 409 last_org_admin，
  形状同 last_platform_admin；不写账号、不写认证事件、不同步身份库、不停用密钥、不撤销会话。
- 启用登录账号不拦；提升第二名启用组织管理员后停用成功并同步身份库与密钥。
- 存量 0 管理员、非管理员成员关系、成员关系停用、已有其他管理员、停用组织仍计数、多组织按编号给出。
- create_auth_account 挂接已有用户（invite 开关两种）冲突返回 409 last_org_admin 且不创建账号；
  其他拒绝契约（invalid_role / account_exists / user_not_found）不变。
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
from server.auth import identity_sync
from server.auth import password_reset as password_reset_routes
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from tests.backend.confirm_fixture import confirm_headers

PASSWORD = "StrongPassw0rd!139"
LAST_ADMIN = "至少保留一个启用中的组织管理员"


def _create_org_keys_db(path: Path) -> None:
    """身份库：组织/用户/成员关系/密钥；u1 是 o1 唯一启用管理员，u3 是 o2 已停用用户的管理员。"""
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
        INSERT INTO organizations VALUES ('o1','t1','internal',1,'研发');
        INSERT INTO organizations VALUES ('o2','t1','internal',1,'外部');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
            VALUES ('u1','t1','internal','alice','Alice',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
            VALUES ('u2','t1','internal','bob','Bob',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
            VALUES ('u3','t1','internal','carol','Carol',0,'disabled');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
            VALUES ('u4','t1','internal','dave','Dave',1,'active');
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u1','o1','org_admin',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u2','o1','org_member',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u3','o2','org_admin',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u4','o2','org_member',1);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account)
            VALUES ('k-u1','t1','SENTINEL-HASH-139-U1',1,'u1',0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account)
            VALUES ('k-u2','t1','SENTINEL-HASH-139-U2',1,'u2',0);
        """
    )
    conn.commit()
    conn.close()


def _rows(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _snapshot(path: Path) -> dict:
    return {
        "users": _rows(path, "SELECT id, enabled, status, display_name FROM users ORDER BY id"),
        "memberships": _rows(
            path,
            "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id, organization_id",
        ),
        "keys": _rows(path, "SELECT id, enabled FROM virtual_keys ORDER BY id"),
    }


def _account(account_id: str, status: str, **overrides) -> dict:
    base = {
        "id": account_id,
        "kind": "internal",
        "login_name": account_id,
        "display_name": account_id,
        "status": status,
    }
    base.update(overrides)
    return base


class IdentitySyncOrgAdminGuardTests(unittest.TestCase):
    """identity_sync 直接写身份库入口的最后启用管理员守卫（AC-3）。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.keys = Path(self.tmp.name) / "keys.db"
        _create_org_keys_db(self.keys)

    def tearDown(self):
        self.tmp.cleanup()

    def _assert_conflict(self, fn, *args, org: str = "o1"):
        with self.assertRaises(Exception) as ctx:
            fn(str(self.keys), *args)
        self.assertIn(f"{LAST_ADMIN}：{org}", str(ctx.exception))

    def test_sync_account_status_and_ensure_user_reject_disabling_last_org_admin(self):
        before = _snapshot(self.keys)

        self._assert_conflict(
            identity_sync.sync_account_status, _account("u1", "disabled"), org="o1"
        )
        self.assertEqual(_snapshot(self.keys), before, "冲突必须整体回滚，零变化")

        self._assert_conflict(
            identity_sync.ensure_user, _account("u1", "disabled"), org="o1"
        )
        self.assertEqual(_snapshot(self.keys), before, "ensure_user 停用最后管理员必须零变化")

        # 不是停用状态：允许更新资料。
        self.assertTrue(
            identity_sync.ensure_user(
                str(self.keys), _account("u1", "active", display_name="Alice New")
            )
        )
        rows = _rows(self.keys, "SELECT display_name, enabled, status FROM users WHERE id='u1'")
        self.assertEqual(rows, [("Alice New", 1, "active")])

        # 提升第二名启用管理员后，停用同步成功并级联停用其名下非服务账号密钥。
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('u9','t1','internal','erin','Erin',1,'active')"
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u9','o1','org_admin',1)"
        )
        conn.commit()
        conn.close()

        self.assertTrue(
            identity_sync.sync_account_status(str(self.keys), _account("u1", "disabled"))
        )
        self.assertEqual(
            _rows(self.keys, "SELECT enabled, status FROM users WHERE id='u1'"),
            [(0, "disabled")],
        )
        keys = dict(_rows(self.keys, "SELECT id, enabled FROM virtual_keys ORDER BY id"))
        self.assertEqual(keys, {"k-u1": 0, "k-u2": 1})

    def test_remove_binding_and_set_binding_reject_last_org_admin_changes(self):
        before = _snapshot(self.keys)

        self._assert_conflict(identity_sync.remove_binding, "u1", "o1", org="o1")
        self.assertEqual(_snapshot(self.keys), before, "移除最后管理员成员关系必须零变化")

        self._assert_conflict(
            identity_sync.set_binding,
            _account("u1", "active"),
            "o1",
            "org_member",
            org="o1",
        )
        self.assertEqual(_snapshot(self.keys), before, "降级最后管理员成员关系必须零变化")

        # 保持管理员角色本身不拦。
        self.assertTrue(
            identity_sync.set_binding(str(self.keys), _account("u1", "active"), "o1", "org_admin")
        )

        # 存量 0 名启用管理员：移除已停用用户的管理员成员关系不被额外阻塞。
        self.assertTrue(identity_sync.remove_binding(str(self.keys), "u3", "o2"))
        self.assertEqual(
            _rows(
                self.keys,
                "SELECT user_role, enabled FROM organization_memberships WHERE user_id='u3' AND organization_id='o2'",
            ),
            [],
        )

        # 提升第二名启用管理员后，移除 u1 成功；u2 成为唯一启用管理员再被保护。
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('u9','t1','internal','erin','Erin',1,'active')"
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u9','o1','org_admin',1)"
        )
        conn.commit()
        conn.close()

        self.assertTrue(identity_sync.remove_binding(str(self.keys), "u1", "o1"))
        self.assertTrue(
            identity_sync.set_binding(str(self.keys), _account("u2", "active"), "o1", "org_admin")
        )
        # 移除 u2 前先移除 o1 的另一名启用管理员 u9，使 u2 成为唯一启用管理员（前提自洽）。
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "DELETE FROM organization_memberships WHERE user_id='u9' AND organization_id='o1'"
        )
        conn.commit()
        conn.close()
        self._assert_conflict(
            identity_sync.set_binding,
            _account("u2", "active"),
            "o1",
            "org_member",
            org="o1",
        )
        self.assertEqual(
            _rows(
                self.keys,
                "SELECT user_role, enabled FROM organization_memberships WHERE user_id='u2' AND organization_id='o1'",
            ),
            [("org_admin", 1)],
        )

    def test_guard_treats_missing_store_or_table_as_no_membership(self):
        account = _account("u-new", "active")
        missing = Path(self.tmp.name) / "missing.db"
        for db in (None, str(missing)):
            self.assertFalse(identity_sync.ensure_user(db, account))
            self.assertFalse(identity_sync.sync_account_status(db, _account("u-new", "disabled")))
            self.assertFalse(identity_sync.set_binding(db, account, "o1", "org_admin"))
            self.assertFalse(identity_sync.remove_binding(db, "u-new", "o1"))

        # 旧部署：有 users / virtual_keys，但没有 organization_memberships 表，按无成员关系处理。
        old = Path(self.tmp.name) / "old.db"
        conn = sqlite3.connect(old)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
            CREATE TABLE users (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
                login_name TEXT, display_name TEXT, name TEXT,
                enabled INTEGER NOT NULL, status TEXT NOT NULL,
                created_at TEXT, updated_at TEXT
            );
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL, user_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO organizations VALUES ('o1','t1','internal',1);
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-old','t1','internal','old','Old','Old',1,'active');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account)
                VALUES ('k-old','t1','SENTINEL-HASH-139-OLD',1,'u-old',0);
            """
        )
        conn.commit()
        conn.close()
        self.assertTrue(
            identity_sync.sync_account_status(str(old), _account("u-old", "disabled"))
        )
        self.assertEqual(
            _rows(old, "SELECT enabled, status FROM users WHERE id='u-old'"), [(0, "disabled")]
        )
        self.assertEqual(_rows(old, "SELECT enabled FROM virtual_keys WHERE id='k-old'"), [(0,)])
        self.assertFalse(identity_sync.set_binding(str(old), account, "o1", "org_admin"))
        self.assertFalse(identity_sync.remove_binding(str(old), "u-old", "o1"))

    def test_guard_fails_closed_when_identity_store_unreadable(self):
        corrupt = Path(self.tmp.name) / "corrupt.db"
        sentinel = b"NOT-A-SQLITE-DATABASE-ISSUE-139-SENTINEL"
        corrupt.write_bytes(sentinel)

        calls = [
            (identity_sync.sync_account_status, (_account("u1", "disabled"),)),
            (identity_sync.ensure_user, (_account("u1", "disabled"),)),
            (identity_sync.remove_binding, ("u1", "o1")),
            (identity_sync.set_binding, (_account("u2", "active"), "o1", "org_member")),
        ]
        for fn, args in calls:
            with self.subTest(fn=fn.__name__):
                try:
                    result = fn(str(corrupt), *args)
                except Exception:
                    continue  # 明确抛错也属失败关闭
                self.assertIsNot(result, True, "身份库存在但读取失败不得按成功处理")
        self.assertEqual(corrupt.read_bytes(), sentinel, "失败关闭不得改写身份库文件")


class AccountLastOrgAdminRouteTests(unittest.IsolatedAsyncioTestCase):
    """登录账号停用/启用接口的最后组织管理员保护（AC-3 路径⑤）。"""

    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.keys = root / "keys.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root_acc, invite = self.store.create_account(
            "root", "internal", "Root", created_by="bootstrap"
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        _create_org_keys_db(self.keys)

        def add_account(account_id: str) -> None:
            # 直接置为启用态并放明显测试哨兵哈希：只有 root 需要真实口令登录，避免测试里反复算口令哈希。
            self.store.create_account(
                account_id, "external", account_id, created_by=self.root_id,
                account_id=account_id, invite=False,
            )
            conn = sqlite3.connect(self.admin)
            conn.execute(
                "UPDATE admin_accounts SET status='active', password_hash='SENTINEL-PASSWORD-HASH-139' WHERE id=?",
                (account_id,),
            )
            conn.commit()
            conn.close()

        # 业务账号：与身份库用户同编号，便于对照身份库与登录账号。
        conn = sqlite3.connect(self.keys)
        # 身份库用户改成与登录账号同编号，避免依赖随机编号。
        conn.executescript(
            """
            DELETE FROM organization_memberships;
            DELETE FROM virtual_keys;
            DELETE FROM users;
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('alice','t1','internal','alice','Alice',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('bob','t1','internal','bob','Bob',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('carol','t1','internal','carol','Carol',0,'disabled');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('dave','t1','internal','dave','Dave',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('erin','t1','internal','erin','Erin',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('frank','t1','internal','frank','Frank',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('grace','t1','internal','grace','Grace',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('ivan','t1','internal','ivan','Ivan',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('judy','t1','internal','judy','Judy',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('kate','t1','internal','kate','Kate',1,'active');
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('alice','o1','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('bob','o1','org_member',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('carol','o2','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('dave','o1','org_admin',0);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('erin','o3','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('erin','o4','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('frank','o5','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('grace','o5','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('ivan','o6','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('judy','o6','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('kate','o7','org_admin',1);
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
                VALUES ('o3','t1','internal',1,'组织三');
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
                VALUES ('o4','t1','internal',1,'组织四');
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
                VALUES ('o5','t1','internal',1,'组织五');
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
                VALUES ('o6','t1','internal',1,'组织六');
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
                VALUES ('o7','t1','internal',0,'停用组织');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account)
                VALUES ('k-alice','t1','SENTINEL-HASH-139-ALICE',1,'alice',0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account)
                VALUES ('k-bob','t1','SENTINEL-HASH-139-BOB',1,'bob',0);
            """
        )
        conn.commit()
        conn.close()
        for account_id in ("alice", "bob", "carol", "dave", "erin", "frank", "grace", "ivan", "judy", "kate"):
            add_account(account_id)
        self.alice_session = self.store.create_session("alice", "127.0.0.1", "ua-alice")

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

    def _event_count(self, event: str, target: str | None = None) -> int:
        conn = sqlite3.connect(self.admin)
        try:
            if target is None:
                row = conn.execute(
                    "SELECT COUNT(*) FROM admin_auth_events WHERE event=?", (event,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM admin_auth_events WHERE event=? AND target_account_id=?",
                    (event, target),
                ).fetchone()
            return int(row[0])
        finally:
            conn.close()

    def _account_status(self, account_id: str) -> str:
        return self.store.get_account(account_id)["status"]

    async def _disable(self, account_id: str) -> httpx.Response:
        headers = await confirm_headers(self.client, "account_disable", account_id, {})
        return await self.client.post(
            f"/api/auth/accounts/{account_id}/disable", headers=headers
        )

    async def _enable(self, account_id: str) -> httpx.Response:
        headers = await confirm_headers(self.client, "account_enable", account_id, {})
        return await self.client.post(
            f"/api/auth/accounts/{account_id}/enable", headers=headers
        )

    async def test_disable_account_rejects_last_org_admin_with_409_and_zero_change(self):
        keys_before = _snapshot(self.keys)
        events_before = {
            event: self._event_count(event)
            for event in ("account_disabled", "write_confirmed", "account_enabled")
        }

        response = await self._disable("alice")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json(),
            {"error": "last_org_admin", "message": f"{LAST_ADMIN}：o1"},
        )
        self.assertEqual(self._account_status("alice"), "active", "不写登录账号")
        self.assertEqual(_snapshot(self.keys), keys_before, "不同步身份库、不停用密钥")
        for event, count in events_before.items():
            self.assertEqual(self._event_count(event), count, f"不写认证事件 {event}")
        self.assertIsNotNone(
            self.store.resolve_session(self.alice_session["token"]),
            "被拒绝的停用不得撤销会话",
        )

    async def test_disable_account_after_second_admin_promoted_and_enable_not_blocked(self):
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('alice2','t1','internal','alice2','Alice2',1,'active')"
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('alice2','o1','org_admin',1)"
        )
        conn.commit()
        conn.close()

        disabled = await self._disable("alice")
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(self._account_status("alice"), "disabled")
        self.assertEqual(
            _rows(self.keys, "SELECT enabled, status FROM users WHERE id='alice'"),
            [(0, "disabled")],
        )
        self.assertEqual(
            _rows(self.keys, "SELECT id, enabled FROM virtual_keys ORDER BY id"),
            [("k-alice", 0), ("k-bob", 1)],
        )
        self.assertIsNone(self.store.resolve_session(self.alice_session["token"]))
        self.assertEqual(self._event_count("account_disabled", "alice"), 1)
        self.assertGreaterEqual(self._event_count("write_confirmed"), 1)

        enabled = await self._enable("alice")
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertEqual(self._account_status("alice"), "active")
        self.assertEqual(
            _rows(self.keys, "SELECT enabled, status FROM users WHERE id='alice'"),
            [(1, "active")],
        )
        self.assertEqual(
            _rows(self.keys, "SELECT enabled FROM virtual_keys WHERE id='k-alice'"), [(0,)]
        )

    async def test_disable_account_stock_zero_non_admin_disabled_membership_and_multi_org(self):
        # 存量 0 管理员（用户已停用）、成员关系停用、非管理员成员关系：不额外阻塞。
        for account_id, label in (
            ("carol", "存量 0 管理员（用户已停用）"),
            ("dave", "成员关系已停用"),
            ("bob", "非管理员成员关系"),
        ):
            response = await self._disable(account_id)
            self.assertEqual(response.status_code, 200, f"{label}: {response.text}")
            self.assertEqual(self._account_status(account_id), "disabled", label)

        # 已有其他启用管理员：允许（o5 还有 frank）。
        grace = await self._disable("grace")
        self.assertEqual(grace.status_code, 200, grace.text)
        self.assertEqual(self._account_status("grace"), "disabled")

        # 多组织唯一管理员：按组织编号升序给出第一个组织；停用组织不豁免。
        multi = await self._disable("erin")
        self.assertEqual(multi.status_code, 409, multi.text)
        self.assertEqual(
            multi.json(),
            {"error": "last_org_admin", "message": f"{LAST_ADMIN}：o3"},
        )
        disabled_org = await self._disable("kate")
        self.assertEqual(disabled_org.status_code, 409, disabled_org.text)
        self.assertEqual(
            disabled_org.json(),
            {"error": "last_org_admin", "message": f"{LAST_ADMIN}：o7"},
        )

    async def test_disable_account_missing_membership_table_allows_and_unreadable_fails_closed(self):
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('olduser','t1','internal','olduser','Old',1,'active')"
        )
        conn.commit()
        conn.close()
        old_account, invite = self.store.create_account(
            "olduser", "external", "Old", created_by=self.root_id, account_id="olduser"
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        old_db = Path(self.tmp.name) / "old-keys.db"
        old_conn = sqlite3.connect(old_db)
        old_conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
            CREATE TABLE users (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
                login_name TEXT, display_name TEXT, name TEXT,
                enabled INTEGER NOT NULL, status TEXT NOT NULL,
                created_at TEXT, updated_at TEXT
            );
            INSERT INTO organizations VALUES ('o1','t1','internal',1);
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('olduser','t1','internal','olduser','Old','Old',1,'active');
            """
        )
        old_conn.commit()
        old_conn.close()
        with mock.patch.object(main, "KEYS_DB", str(old_db)):
            allowed = await self._disable(old_account["id"])
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(self._account_status("olduser"), "disabled")
        self.assertEqual(
            _rows(old_db, "SELECT enabled, status FROM users WHERE id='olduser'"),
            [(0, "disabled")],
        )

        # 身份库存在但读取失败：失败关闭，不写账号、不写认证事件。
        corrupt = Path(self.tmp.name) / "corrupt-keys.db"
        corrupt.write_bytes(b"NOT-A-SQLITE-DATABASE-ISSUE-139-SENTINEL")
        before_events = self._event_count("account_disabled", "bob")
        with mock.patch.object(main, "KEYS_DB", str(corrupt)):
            refused = await self._disable("bob")
        self.assertFalse(200 <= refused.status_code < 300, refused.text)
        self.assertEqual(self._account_status("bob"), "active", "读取失败不得停用账号")
        self.assertEqual(self._event_count("account_disabled", "bob"), before_events)


class CreateAuthAccountLastOrgAdminTests(unittest.IsolatedAsyncioTestCase):
    """create_auth_account 挂接已有用户的最后组织管理员预检（AC-3）。"""

    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.keys = root / "keys.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root_acc, invite = self.store.create_account(
            "root", "internal", "Root", created_by="bootstrap"
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
            CREATE TABLE users (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
                login_name TEXT, display_name TEXT, name TEXT,
                enabled INTEGER NOT NULL, status TEXT NOT NULL
            );
            CREATE TABLE organization_memberships (
                user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL, user_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO organizations VALUES ('o1','t1','internal',1);
            INSERT INTO organizations VALUES ('o2','t1','internal',1);
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-last','t1','internal','lastuser','Last','Last',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-last-b','t1','internal','lastuserb','LastB','LastB',1,'active');
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('u-last-b','o2','org_admin',1);
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-other','t1','internal','otheruser','Other','Other',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-second','t1','internal','second','Second','Second',1,'active');
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('u-last','o1','org_admin',1);
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('u-other','o1','org_member',1);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account)
                VALUES ('k-last','t1','SENTINEL-HASH-139-LAST',1,'u-last',0);
            """
        )
        conn.commit()
        conn.close()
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

    async def _create(self, body: dict) -> httpx.Response:
        target = str(body.get("login_name") or body.get("user_id") or "account")
        headers = await confirm_headers(self.client, "account_create", target, body)
        return await self.client.post("/api/auth/accounts", json=body, headers=headers)

    def _event_count(self, event: str) -> int:
        conn = sqlite3.connect(self.admin)
        try:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM admin_auth_events WHERE event=?", (event,)
                ).fetchone()[0]
            )
        finally:
            conn.close()

    def _user_state(self) -> list[tuple]:
        return _rows(
            self.keys,
            "SELECT id, enabled, status FROM users WHERE id='u-last' ORDER BY id",
        )

    async def test_create_auth_account_attaching_last_org_admin_returns_409_without_side_effects(
        self,
    ):
        before_events = {
            event: self._event_count(event)
            for event in ("account_created", "invite_issued", "write_confirmed")
        }
        user_before = self._user_state()

        for invite, user_id, org_id, login in (
            (True, "u-last", "o1", "last-login"),
            (False, "u-last-b", "o2", "last-login-b"),
        ):
            with self.subTest(invite=invite):
                body = {
                    "user_id": user_id,
                    "login_name": login,
                    "display_name": "Last",
                    "kind": "internal",
                    "role": "internal_readonly",
                    "invite": invite,
                }
                response = await self._create(body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(
                    response.json(),
                    {"error": "last_org_admin", "message": f"{LAST_ADMIN}：{org_id}"},
                )
                self.assertIsNone(self.store.find_account_by_login(login))
                self.assertEqual(
                    _rows(
                        self.keys,
                        "SELECT enabled, status FROM users WHERE id=?",
                        (user_id,),
                    ),
                    [(1, "active")],
                    "不写用户启用状态",
                )
                for event, count in before_events.items():
                    self.assertEqual(self._event_count(event), count, event)

        # 其他拒绝契约沿用既有契约（表单校验 422、参数 422、用户不存在 404）。
        invalid_role = await self._create(
            {
                "user_id": "u-last",
                "login_name": "last-bad-role",
                "display_name": "Last",
                "kind": "internal",
                "role": "not_a_role",
            }
        )
        self.assertEqual(invalid_role.status_code, 422, invalid_role.text)
        self.assertEqual(invalid_role.json()["error"], "form_validation_failed")
        self.assertIsNone(self.store.find_account_by_login("last-bad-role"))

        invalid_params = await self._create(
            {
                "user_id": "   ",
                "login_name": "blank-user-id",
                "display_name": "Blank",
                "kind": "internal",
                "role": "internal_readonly",
            }
        )
        self.assertEqual(invalid_params.status_code, 422, invalid_params.text)
        self.assertEqual(invalid_params.json()["error"], "invalid_parameters")

        missing = await self._create(
            {
                "user_id": "u-missing",
                "login_name": "missing-login",
                "display_name": "Missing",
                "kind": "internal",
                "role": "internal_readonly",
            }
        )
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["error"], "user_not_found")

        # 非最后管理员可挂接；已有账号再挂接仍是 account_exists。
        attached_other = await self._create(
            {
                "user_id": "u-other",
                "login_name": "other-login",
                "display_name": "Other",
                "kind": "internal",
                "role": "internal_readonly",
            }
        )
        self.assertEqual(attached_other.status_code, 200, attached_other.text)
        self.assertEqual(attached_other.json()["account"]["id"], "u-other")
        exists = await self._create(
            {
                "user_id": "u-other",
                "login_name": "other-login",
                "display_name": "Other",
                "kind": "internal",
                "role": "internal_readonly",
            }
        )
        self.assertEqual(exists.status_code, 409, exists.text)
        self.assertEqual(exists.json()["error"], "account_exists")

        # 提升第二名启用组织管理员后，挂接最后管理员成功。
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u-second','o1','org_admin',1)"
        )
        conn.commit()
        conn.close()
        attached = await self._create(
            {
                "user_id": "u-last",
                "login_name": "last-login",
                "display_name": "Last",
                "kind": "internal",
                "role": "internal_readonly",
            }
        )
        self.assertEqual(attached.status_code, 200, attached.text)
        self.assertEqual(attached.json()["account"]["id"], "u-last")
        self.assertIsNotNone(self.store.find_account_by_login("last-login"))
        self.assertEqual(
            _rows(self.keys, "SELECT enabled, status FROM users WHERE id='u-second'"),
            [(1, "active")],
            "组织仍有其他启用管理员",
        )


if __name__ == "__main__":
    unittest.main()
