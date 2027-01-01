"""#138 用户详情管理登录账号与认证动作（AC-1~AC-4）后端接口守卫。

真实路由（httpx ASGITransport）+ 临时 SQLite 管理库 / 身份库 + 真实登录 Cookie 会话；
不访问网络、不写生产库、不硬编码日期与端口；临时目录由 TemporaryDirectory 在 tearDown 清理。
设计：docs/design/138-用户详情管理登录账号与认证动作.md；测试方案：docs/test/138-用户详情管理登录账号与认证动作.md。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.parse import unquote

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import password_reset as password_reset_routes
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from tests.backend.confirm_fixture import confirm_headers, preview_token

PASSWORD = "StrongPassw0rd!"
NEW_PASSWORD = "Sentinel-New-Pass-138!x"
WRONG_ADMIN_PASSWORD = "Sentinel-Wrong-Admin-138!"


class _LogCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def _create_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, name TEXT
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
        INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');
        INSERT INTO organizations VALUES ('org-b','t1','internal',1,'外部');
        """
    )
    conn.commit()
    conn.close()


class UserAccountActionsTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.keys = root / "keys.db"
        self.registry = root / "reg.db"
        self.usage = root / "usage.db"
        _create_keys_db(self.keys)
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.dict("os.environ", {"MAX_SESSIONS_PER_ACCOUNT": "10"}),
            mock.patch.object(
                password_reset_routes,
                "_FORGOT_LIMITER",
                LoginRateLimiter(window_seconds=900, limit=10, lock_seconds=900),
            ),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.clients: list[httpx.AsyncClient] = []
        self.logs = _LogCollector()
        self._loggers = [logging.getLogger(), logging.getLogger("agw.admin"), logging.getLogger("agw.confirm")]
        for logger in self._loggers:
            logger.addHandler(self.logs)
        self.root_acc, root_invite = self.store.create_account(
            "root", "internal", "Root", created_by="bootstrap",
        )
        self.store.accept_invite(root_invite["token"], PASSWORD)
        self.root_id = self.root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        self.root_client = await self.login_as("root")

    async def asyncTearDown(self) -> None:
        for client in self.clients:
            await client.aclose()
        for logger in self._loggers:
            logger.removeHandler(self.logs)
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def new_client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        )
        self.clients.append(client)
        return client

    async def login_as(self, login_name: str, password: str = PASSWORD) -> httpx.AsyncClient:
        client = self.new_client()
        res = await client.post("/api/auth/login", json={"username": login_name, "password": password})
        self.assertEqual(res.status_code, 200)
        return client

    async def try_login(self, login_name: str, password: str = PASSWORD) -> httpx.Response:
        return await self.new_client().post(
            "/api/auth/login", json={"username": login_name, "password": password},
        )

    def make_account(
        self,
        login_name: str,
        kind: str = "internal",
        *,
        role: str | None = None,
        password: str = PASSWORD,
        accept: bool = True,
        email: str | None = None,
    ) -> tuple[dict, dict | None]:
        account, invite = self.store.create_account(
            login_name, kind, login_name, created_by=self.root_id, email=email,
        )
        if accept:
            self.store.accept_invite(invite["token"], password)
        if role and kind == "internal":
            self.perm.set_role(account["id"], role, updated_by="test")
        return self.store.get_account(account["id"]), invite

    def add_membership(self, user_id: str, org_id: str, role: str) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?, ?, ?, 1)",
            (user_id, org_id, role),
        )
        conn.commit()
        conn.close()

    def add_key(self, key_id: str, user_id: str, *, service: bool = False, enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account) "
            "VALUES (?, 't1', ?, ?, ?, ?)",
            (key_id, "hash-" + key_id, enabled, user_id, 1 if service else 0),
        )
        conn.commit()
        conn.close()

    def identity_rows(self) -> dict:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            users = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM users").fetchall()}
            keys = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM virtual_keys").fetchall()}
            return {"users": users, "keys": keys}
        finally:
            conn.close()

    def insert_identity_user(self, user_id: str, login_name: str, kind: str = "internal") -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?, 't1', ?, ?, ?, ?, 1, 'active')",
            (user_id, kind, login_name, login_name, login_name),
        )
        conn.commit()
        conn.close()

    def auth_events(self, event: str | None = None) -> list[dict]:
        return self.store.list_auth_events(limit=200, event=event)

    def audit_blob(self) -> str:
        return json.dumps(self.auth_events(), ensure_ascii=False, default=str)

    def log_blob(self) -> str:
        return "\n".join(self.logs.lines)

    def reset_token_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM password_reset_tokens").fetchall()]
        finally:
            conn.close()


class AccountInviteRoleTests(UserAccountActionsTestBase):
    async def test_ac1_link_existing_user_create_confirm_gate_and_link_once(self) -> None:
        self.insert_identity_user("u-link-138", "linked138")
        body = {
            "user_id": "u-link-138",
            "login_name": "linked138",
            "kind": "internal",
            "display_name": "关联用户",
            "role": "internal_readonly",
        }
        # 取消等价于不请求/缺确认令牌：拒绝且零变化
        missing = await self.root_client.post("/api/auth/accounts", json=body)
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "confirm_required")
        self.assertIsNone(self.store.find_account_by_login("linked138"))
        self.assertEqual(self.auth_events("account_created"), [])

        bad = await self.root_client.post(
            "/api/auth/accounts", json=body, headers={"X-Confirm-Token": "bogus-confirm-token"},
        )
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(bad.json()["error"], "confirm_invalid")
        self.assertIsNone(self.store.find_account_by_login("linked138"))

        token = await preview_token(self.root_client, "account_create", "linked138", body)
        created = await self.root_client.post(
            "/api/auth/accounts", json=body, headers={"X-Confirm-Token": token},
        )
        self.assertEqual(created.status_code, 200)
        payload = created.json()
        account = payload["account"]
        self.assertEqual(account["id"], "u-link-138")
        self.assertEqual(account["login_name"], "linked138")
        self.assertEqual(account["kind"], "internal")
        self.assertEqual(account["role"], "internal_readonly")
        self.assertEqual(account["status"], "invited")
        invite = payload["invite"]
        invite_token = invite["token"]
        self.assertTrue(invite_token)
        self.assertTrue(invite["link"].startswith("/accept-invite#token="))

        info = await self.root_client.post("/api/auth/invite/info", json={"token": invite_token})
        self.assertEqual(info.status_code, 200)
        self.assertTrue(info.json()["valid"])

        # 一次性链接只在本次结果出现：账号详情、邀请记录与审计/日志都不再返回明文
        detail = await self.root_client.get("/api/auth/accounts/u-link-138")
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn(invite_token, detail.text)
        self.assertNotIn(invite["link"], detail.text)
        listing = await self.root_client.get("/api/auth/accounts/u-link-138/invitations")
        self.assertEqual(listing.status_code, 200)
        self.assertNotIn(invite_token, listing.text)
        self.assertNotIn(invite["link"], listing.text)
        self.assertNotIn(invite_token, self.audit_blob())
        self.assertNotIn(invite_token, self.log_blob())
        target_invites = [
            e for e in self.auth_events("invite_issued")
            if e.get("target_account_id") == "u-link-138"
        ]
        self.assertEqual(len(target_invites), 1)
        self.assertEqual(self.auth_events("account_created")[0]["detail"].get("kind"), "internal")

    async def test_ac1_resend_invite_confirm_gate_old_link_invalid_and_single_use(self) -> None:
        account, first = self.make_account("resend138", kind="internal", accept=False)
        first_token = first["token"]
        # 缺令牌：拒绝且旧邀请仍有效
        missing = await self.root_client.post(f"/api/auth/accounts/{account['id']}/invite")
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "confirm_required")
        info = await self.root_client.post("/api/auth/invite/info", json={"token": first_token})
        self.assertTrue(info.json()["valid"])

        bad = await self.root_client.post(
            f"/api/auth/accounts/{account['id']}/invite",
            headers={"X-Confirm-Token": "bogus-confirm-token"},
        )
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(bad.json()["error"], "confirm_invalid")

        headers = await confirm_headers(self.root_client, "account_invite", account["id"], {})
        resent = await self.root_client.post(
            f"/api/auth/accounts/{account['id']}/invite", headers=headers,
        )
        self.assertEqual(resent.status_code, 200)
        new_token = resent.json()["invite"]["token"]
        self.assertNotEqual(new_token, first_token)
        # 同一确认令牌只能用一次
        again = await self.root_client.post(
            f"/api/auth/accounts/{account['id']}/invite", headers=headers,
        )
        self.assertEqual(again.status_code, 403)
        self.assertEqual(again.json()["error"], "confirm_consumed")

        old_info = await self.root_client.post("/api/auth/invite/info", json={"token": first_token})
        self.assertEqual(old_info.status_code, 200)
        self.assertFalse(old_info.json()["valid"])
        new_info = await self.root_client.post("/api/auth/invite/info", json={"token": new_token})
        self.assertTrue(new_info.json()["valid"])
        # 旧链接接受失败
        anon = self.new_client()
        old_accept = await anon.post(
            "/api/auth/invite/accept", json={"token": first_token, "password": PASSWORD},
        )
        self.assertEqual(old_accept.status_code, 400)
        self.assertEqual(old_accept.json()["error"], "invite_invalid")
        for secret in (first_token, new_token):
            self.assertNotIn(secret, self.audit_blob())
            self.assertNotIn(secret, self.log_blob())

    async def test_ac1_role_change_internal_only_revokes_sessions_audit_and_zero_change(self) -> None:
        target, _ = self.make_account("role138", kind="internal", role="internal_readonly")
        target_client = await self.login_as("role138")
        second_session = self.store.create_session(target["id"], "10.0.0.9", "second-agent")
        self.assertEqual(
            (await self.root_client.get(f"/api/auth/accounts/{target['id']}")).status_code, 200,
        )

        missing = await self.root_client.post(
            f"/api/auth/accounts/{target['id']}/role", json={"role": "ops"},
        )
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "confirm_required")
        self.assertEqual(self.perm.get_role(target["id"]), "internal_readonly")
        self.assertEqual((await target_client.get("/api/auth/session")).status_code, 200)

        bad = await self.root_client.post(
            f"/api/auth/accounts/{target['id']}/role",
            json={"role": "ops"},
            headers={"X-Confirm-Token": "bogus-confirm-token"},
        )
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(self.perm.get_role(target["id"]), "internal_readonly")

        headers = await confirm_headers(self.root_client, "account_role", target["id"], {"role": "ops"})
        changed = await self.root_client.post(
            f"/api/auth/accounts/{target['id']}/role", json={"role": "ops"}, headers=headers,
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.json()["account"]["role"], "ops")
        self.assertGreaterEqual(changed.json()["revoked_sessions"], 2)
        self.assertEqual(self.perm.get_role(target["id"]), "ops")
        # 目标现有会话下一次请求即失效
        self.assertEqual((await target_client.get("/api/auth/session")).status_code, 401)
        self.assertIsNone(self.store.resolve_session(second_session["token"]))
        role_events = self.auth_events("role_changed")
        self.assertEqual(len(role_events), 1)
        detail = role_events[0]["detail"]
        self.assertEqual((detail.get("before"), detail.get("after")), ("internal_readonly", "ops"))

        # 外部账号不出现改角色：直接调用被拒且零变化
        ext, _ = self.make_account("ext-role-138", kind="external")
        ext_denied = await self.root_client.post(
            f"/api/auth/accounts/{ext['id']}/role", json={"role": "ops"},
        )
        self.assertEqual(ext_denied.status_code, 400)
        self.assertEqual(ext_denied.json()["error"], "role_not_applicable")
        self.assertIsNone(self.perm.get_role(ext["id"]))


class PasswordResetTests(UserAccountActionsTestBase):
    async def test_ac2_internal_reset_link_rejected_readable_no_token_no_audit(self) -> None:
        internal, _ = self.make_account("internal-link-138", kind="internal", role="internal_readonly")
        res = await self.root_client.post(f"/api/auth/accounts/{internal['id']}/reset-link")
        self.assertEqual(res.status_code, 400)
        body = res.json()
        self.assertEqual(body["error"], "reset_not_applicable")
        self.assertIn("内部账号不提供自助找回", body["message"])
        self.assertIn("管理员重置密码", body["message"])
        self.assertIn("单点登录", body["message"])
        self.assertEqual(self.reset_token_rows(), [])
        self.assertEqual(self.auth_events("password_reset_link_issued"), [])

        ext_invited, _ = self.make_account("ext-invited-138", kind="external", accept=False)
        not_active = await self.root_client.post(f"/api/auth/accounts/{ext_invited['id']}/reset-link")
        self.assertEqual(not_active.status_code, 409)
        self.assertEqual(not_active.json()["error"], "account_not_active")
        self.assertEqual(self.reset_token_rows(), [])
        self.assertEqual(self.auth_events("password_reset_link_issued"), [])

    async def test_ac2_external_reset_link_delivery_states_ttl_single_use_regenerate(self) -> None:
        ext, _ = self.make_account("ext-link-138", kind="external")
        url = f"/api/auth/accounts/{ext['id']}/reset-link"

        async def issue(**patch_kwargs) -> httpx.Response:
            with mock.patch.multiple(password_reset_routes, **patch_kwargs):
                return await self.root_client.post(url)

        # 1) 系统邮件入队：pending / sending / sent / failed
        for status in ("pending", "sending", "sent", "failed"):
            res = await issue(
                _enqueue_password_reset=mock.Mock(return_value={"id": "del-138", "status": status}),
            )
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["delivered"])
            self.assertEqual(body["delivery"]["status"], status)
            self.assertTrue(body["link"].startswith("/reset-password#token="))
            self.assertIn("expires_at", body)
            # 链接 10 分钟有效（相对当前时间判断，不写死日期）
            expires = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
            delta = (expires - datetime.now(timezone.utc)).total_seconds()
            self.assertGreater(delta, 540)
            self.assertLessEqual(delta, 610)
            self.assertNotIn(body["link"].split("token=", 1)[1], self.audit_blob())

        # 2) 未配置渠道 → delivered=false 带人工链接；立即核验 10 分钟有效与单次消费
        no_channel = await issue(
            _enqueue_password_reset=mock.Mock(return_value=None),
            _email_channel=mock.Mock(return_value=None),
        )
        self.assertEqual(no_channel.status_code, 200)
        body = no_channel.json()
        self.assertFalse(body["delivered"])
        self.assertFalse(body["email_channel_configured"])
        link1 = body["link"]
        token1 = unquote(link1.split("token=", 1)[1])
        info = await self.new_client().post("/api/auth/reset-password/info", json={"token": token1})
        self.assertTrue(info.json()["valid"])
        accept1 = await self.new_client().post(
            "/api/auth/reset-password/accept",
            json={"token": token1, "password": NEW_PASSWORD},
        )
        self.assertEqual(accept1.status_code, 200)
        used = await self.new_client().post(
            "/api/auth/reset-password/accept",
            json={"token": token1, "password": NEW_PASSWORD},
        )
        self.assertEqual(used.status_code, 400)
        self.assertEqual(used.json()["error"], "reset_used")
        info_after = await self.new_client().post("/api/auth/reset-password/info", json={"token": token1})
        self.assertFalse(info_after.json()["valid"])

        # 3) 旧渠道成功 → delivered=true 无 delivery
        old_ok = await issue(
            _enqueue_password_reset=mock.Mock(return_value=None),
            _email_channel=mock.Mock(return_value={"id": "ch-138", "kind": "email", "config": {}}),
            _to_thread_deliver=mock.AsyncMock(return_value=None),
        )
        self.assertEqual(old_ok.status_code, 200)
        self.assertTrue(old_ok.json()["delivered"])
        self.assertTrue(old_ok.json()["email_channel_configured"])
        self.assertIsNone(old_ok.json().get("delivery"))

        # 4) 旧渠道失败 → 502 带 link / expires_at / delivered=false / detail
        old_fail = await issue(
            _enqueue_password_reset=mock.Mock(return_value=None),
            _email_channel=mock.Mock(return_value={"id": "ch-138", "kind": "email", "config": {}}),
            _to_thread_deliver=mock.AsyncMock(return_value="SMTP 发送超时"),
        )
        self.assertEqual(old_fail.status_code, 502)
        fail_body = old_fail.json()
        self.assertEqual(fail_body["error"], "reset_email_failed")
        self.assertFalse(fail_body["delivered"])
        self.assertTrue(fail_body["link"].startswith("/reset-password#token="))
        self.assertIn("expires_at", fail_body)
        self.assertIn("重置链接邮件发送失败", fail_body["detail"])
        self.assertIn("SMTP 发送超时", fail_body["detail"])

        # 5) 重新生成使旧链接失效，新链接可用
        regen_a = await issue(
            _enqueue_password_reset=mock.Mock(return_value=None),
            _email_channel=mock.Mock(return_value=None),
        )
        regen_b = await issue(
            _enqueue_password_reset=mock.Mock(return_value=None),
            _email_channel=mock.Mock(return_value=None),
        )
        token_a = unquote(regen_a.json()["link"].split("token=", 1)[1])
        token_b = unquote(regen_b.json()["link"].split("token=", 1)[1])
        self.assertNotEqual(token_a, token_b)
        old_accept = await self.new_client().post(
            "/api/auth/reset-password/accept", json={"token": token_a, "password": NEW_PASSWORD},
        )
        self.assertEqual(old_accept.status_code, 400)
        new_accept = await self.new_client().post(
            "/api/auth/reset-password/accept", json={"token": token_b, "password": NEW_PASSWORD},
        )
        self.assertEqual(new_accept.status_code, 200)
        issued_events = self.auth_events("password_reset_link_issued")
        self.assertGreaterEqual(len(issued_events), 6)
        blob = self.audit_blob()
        for secret in (token1, token_a, token_b, NEW_PASSWORD):
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, self.log_blob())

    async def test_ac2_admin_reset_password_wrong_right_confirm_gate_and_audit(self) -> None:
        target, _ = self.make_account("reset-target-138", kind="internal", role="internal_readonly")
        target_client = await self.login_as("reset-target-138")
        other_session = self.store.create_session(target["id"], "10.0.0.10", "second-agent")
        url = f"/api/auth/accounts/{target['id']}/reset-password"

        # 错误管理员密码：可读拒绝 + 既有 reauth_failed 失败审计 + 目标零变化
        wrong = await self.root_client.post(
            url, json={"admin_password": WRONG_ADMIN_PASSWORD, "new_password": NEW_PASSWORD},
        )
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(wrong.json()["error"], "admin_password_invalid")
        self.assertEqual(wrong.json()["message"], "管理员密码不正确。")
        failures = [e for e in self.auth_events("reauth_failed") if (e.get("detail") or {}).get("scope") == "account.reset_password"]
        self.assertTrue(failures)
        self.assertEqual(failures[0]["actor_id"], self.root_id)
        after_wrong = self.store.get_account(target["id"])
        self.assertEqual(after_wrong["status"], "active")
        self.assertFalse(after_wrong["must_change_password"])
        self.assertEqual(self.perm.get_role(target["id"]), "internal_readonly")
        self.assertTrue(self.store.authenticate_password("reset-target-138", PASSWORD))
        self.assertEqual((await target_client.get("/api/auth/session")).status_code, 200)
        self.assertIsNotNone(self.store.resolve_session(other_session["token"]))

        # 缺确认令牌 / 错误确认令牌：零变化
        for headers, code in (
            ({}, "confirm_required"),
            ({"X-Confirm-Token": "bogus-confirm-token"}, "confirm_invalid"),
        ):
            denied = await self.root_client.post(
                url, json={"admin_password": PASSWORD, "new_password": NEW_PASSWORD}, headers=headers,
            )
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error"], code)
            self.assertTrue(self.store.authenticate_password("reset-target-138", PASSWORD))
            self.assertEqual((await target_client.get("/api/auth/session")).status_code, 200)

        headers = await confirm_headers(
            self.root_client, "account_reset_password", target["id"],
            {"admin_password": PASSWORD, "new_password": NEW_PASSWORD},
        )
        ok = await self.root_client.post(
            url, json={"admin_password": PASSWORD, "new_password": NEW_PASSWORD}, headers=headers,
        )
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["account"]["must_change_password"])
        self.assertTrue(self.store.authenticate_password("reset-target-138", NEW_PASSWORD))
        self.assertFalse(self.store.authenticate_password("reset-target-138", PASSWORD))
        self.assertEqual((await target_client.get("/api/auth/session")).status_code, 401)
        self.assertIsNone(self.store.resolve_session(other_session["token"]))
        events = self.auth_events("password_reset")
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["detail"]["must_change_password_after"])
        blob = self.audit_blob()
        for secret in (PASSWORD, NEW_PASSWORD, WRONG_ADMIN_PASSWORD):
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, self.log_blob())


class AccountLifecycleTests(UserAccountActionsTestBase):
    async def test_ac3_disable_enable_sessions_login_identity_sync_keys_service_exempt(self) -> None:
        target, _ = self.make_account("toggle-138", kind="internal", role="internal_readonly")
        target_client = await self.login_as("toggle-138")
        self.add_key("k-non-138", target["id"], service=False, enabled=1)
        self.add_key("k-svc-138", target["id"], service=True, enabled=1)
        self.add_key("k-other-138", "someone-else-138", service=False, enabled=1)
        # #139 组织最后管理员保护另行生效；这里目标是非唯一组织管理员，账号停用不越权拦截
        self.add_membership(target["id"], "org-a", "org_admin")
        self.add_membership("another-org-admin-138", "org-a", "org_admin")
        url = f"/api/auth/accounts/{target['id']}"

        missing = await self.root_client.post(f"{url}/disable")
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "confirm_required")
        self.assertEqual(self.store.get_account(target["id"])["status"], "active")

        bad = await self.root_client.post(
            f"{url}/disable", headers={"X-Confirm-Token": "bogus-confirm-token"},
        )
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(self.store.get_account(target["id"])["status"], "active")

        disabled = await self.root_client.post(
            f"{url}/disable",
            headers=await confirm_headers(self.root_client, "account_disable", target["id"], {}),
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(disabled.json()["account"]["status"], "disabled")
        # 旧会话立即失效、新登录被拒
        self.assertEqual((await target_client.get("/api/auth/session")).status_code, 401)
        denied_login = await self.try_login("toggle-138")
        self.assertEqual(denied_login.status_code, 401)
        # 身份用户同步为停用；非服务账号密钥级联停用，服务账号密钥与其他账号密钥不受影响
        rows = self.identity_rows()
        self.assertEqual(rows["users"][target["id"]]["enabled"], 0)
        self.assertEqual(rows["users"][target["id"]]["status"], "disabled")
        self.assertEqual(rows["keys"]["k-non-138"]["enabled"], 0)
        self.assertEqual(rows["keys"]["k-svc-138"]["enabled"], 1)
        self.assertEqual(rows["keys"]["k-other-138"]["enabled"], 1)
        self.assertIn("account_disabled", [e["event"] for e in self.auth_events()])

        # 启用：恢复登录与身份用户状态，但不自动恢复已停用密钥
        missing_enable = await self.root_client.post(f"{url}/enable")
        self.assertEqual(missing_enable.status_code, 403)
        enabled = await self.root_client.post(
            f"{url}/enable",
            headers=await confirm_headers(self.root_client, "account_enable", target["id"], {}),
        )
        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(enabled.json()["account"]["status"], "active")
        rows = self.identity_rows()
        self.assertEqual(rows["users"][target["id"]]["enabled"], 1)
        self.assertEqual(rows["users"][target["id"]]["status"], "active")
        self.assertEqual(rows["keys"]["k-non-138"]["enabled"], 0)
        self.assertEqual(rows["keys"]["k-svc-138"]["enabled"], 1)
        relogin = await self.try_login("toggle-138")
        self.assertEqual(relogin.status_code, 200)
        self.assertIn("account_enabled", [e["event"] for e in self.auth_events()])
        blob = self.audit_blob()
        self.assertNotIn(PASSWORD, blob)
        self.assertNotIn("hash-k-non-138", blob)

    async def test_ac3_last_platform_admin_role_and_disable_rejected_409_zero_change(self) -> None:
        self.assertEqual(self.perm.active_platform_admin_count(), 1)
        role_url = f"/api/auth/accounts/{self.root_id}/role"
        disable_url = f"/api/auth/accounts/{self.root_id}/disable"

        # 缺/错确认令牌：零变化
        for headers, code in (
            ({}, "confirm_required"),
            ({"X-Confirm-Token": "bogus-confirm-token"}, "confirm_invalid"),
        ):
            denied = await self.root_client.post(role_url, json={"role": "ops"}, headers=headers)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error"], code)
            denied_disable = await self.root_client.post(disable_url, headers=headers)
            self.assertEqual(denied_disable.status_code, 403)
            self.assertEqual(denied_disable.json()["error"], code)

        # 最后启用平台超管：改角色与停用均被后端拒绝并给可读 409 原因
        role_headers = await confirm_headers(self.root_client, "account_role", self.root_id, {"role": "ops"})
        role_res = await self.root_client.post(role_url, json={"role": "ops"}, headers=role_headers)
        self.assertEqual(role_res.status_code, 409)
        self.assertEqual(role_res.json()["error"], "last_platform_admin")
        self.assertEqual(role_res.json()["message"], "至少保留一个启用的平台超管。")
        disable_headers = await confirm_headers(self.root_client, "account_disable", self.root_id, {})
        disable_res = await self.root_client.post(disable_url, headers=disable_headers)
        self.assertEqual(disable_res.status_code, 409)
        self.assertEqual(disable_res.json()["error"], "last_platform_admin")
        self.assertEqual(disable_res.json()["message"], "至少保留一个启用的平台超管。")
        self.assertEqual(self.store.get_account(self.root_id)["status"], "active")
        self.assertEqual(self.perm.get_role(self.root_id), "platform_admin")
        self.assertEqual((await self.root_client.get("/api/auth/session")).status_code, 200)
        self.assertEqual(self.auth_events("role_changed"), [])
        self.assertEqual(self.auth_events("account_disabled"), [])

        # 有第二名启用平台超管时允许停用其中一个；剩最后一名后再次拒绝
        second, _ = self.make_account("second-admin-138", kind="internal", role="platform_admin")
        self.assertEqual(self.perm.active_platform_admin_count(), 2)
        disabled_second = await self.root_client.post(
            f"/api/auth/accounts/{second['id']}/disable",
            headers=await confirm_headers(self.root_client, "account_disable", second["id"], {}),
        )
        self.assertEqual(disabled_second.status_code, 200)
        self.assertEqual(self.perm.active_platform_admin_count(), 1)
        role_res_again = await self.root_client.post(
            role_url, json={"role": "ops"},
            headers=await confirm_headers(self.root_client, "account_role", self.root_id, {"role": "ops"}),
        )
        self.assertEqual(role_res_again.status_code, 409)
        self.assertEqual(role_res_again.json()["error"], "last_platform_admin")


class SessionAndPermissionTests(UserAccountActionsTestBase):
    async def test_ac4_sessions_list_fields_revoke_single_and_all_immediate_audit_no_token(self) -> None:
        target, _ = self.make_account("sessions-138", kind="internal", role="internal_readonly")
        client_a = await self.login_as("sessions-138")
        client_b = await self.login_as("sessions-138")
        token_a = client_a.cookies.get(main.COOKIE_NAME)
        token_b = client_b.cookies.get(main.COOKIE_NAME)
        session_a = self.store.resolve_session(token_a)
        session_b = self.store.resolve_session(token_b)
        self.assertIsNotNone(session_a)
        self.assertIsNotNone(session_b)
        self.assertNotEqual(session_a["session_id"], session_b["session_id"])

        # 会话列表字段与当前会话标记
        own = await self.root_client.get(f"/api/auth/accounts/{self.root_id}")
        self.assertEqual(own.status_code, 200)
        own_sessions = own.json()["sessions"]
        current = [s for s in own_sessions if s["is_current"]]
        self.assertEqual(len(current), 1)
        root_token = self.root_client.cookies.get(main.COOKIE_NAME)
        self.assertEqual(current[0]["id"], self.store.resolve_session(root_token)["session_id"])
        for field in ("id", "created_at", "last_seen_at", "source_ip", "user_agent", "is_current"):
            self.assertIn(field, current[0])
        self.assertNotIn("token", current[0])
        self.assertNotIn("token_hash", current[0])
        self.assertNotIn(root_token, own.text)

        listing = await self.root_client.get(f"/api/auth/accounts/{target['id']}")
        self.assertEqual(listing.status_code, 200)
        rows = listing.json()["sessions"]
        self.assertEqual(
            {row["id"] for row in rows},
            {session_a["session_id"], session_b["session_id"]},
        )
        self.assertTrue(all(row["is_current"] is False for row in rows))
        self.assertNotIn(token_a, listing.text)
        self.assertNotIn(token_b, listing.text)

        # 踢出单条：仅该会话下一次请求失效，其他会话不受影响
        single = await self.root_client.delete(
            f"/api/auth/accounts/{target['id']}/sessions/{session_a['session_id']}",
        )
        self.assertEqual(single.status_code, 200)
        self.assertTrue(single.json()["revoked"])
        self.assertEqual((await client_a.get("/api/auth/session")).status_code, 401)
        self.assertEqual((await client_b.get("/api/auth/session")).status_code, 200)
        self.assertIsNone(self.store.resolve_session(token_a))
        self.assertIsNotNone(self.store.resolve_session(token_b))

        # 踢出全部：剩余会话全部立即失效
        all_res = await self.root_client.post(
            f"/api/auth/accounts/{target['id']}/sessions/revoke-all", json={},
        )
        self.assertEqual(all_res.status_code, 200)
        self.assertGreaterEqual(all_res.json()["revoked"], 1)
        self.assertEqual((await client_b.get("/api/auth/session")).status_code, 401)
        self.assertIsNone(self.store.resolve_session(token_b))
        revoked_events = self.auth_events("session_revoked")
        self.assertGreaterEqual(len(revoked_events), 2)
        blob = self.audit_blob()
        for secret in (token_a, token_b, root_token):
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, self.log_blob())

    async def test_ac4_no_account_read_write_roles_denied_zero_change(self) -> None:
        targets = {}
        for login, role in (
            ("ops-138", "ops"),
            ("cost-138", "cost_admin"),
            ("readonly-138", "internal_readonly"),
        ):
            acc, _ = self.make_account(login, kind="internal", role=role)
            targets[login] = (acc, await self.login_as(login))
        # 外部账号由组织成员关系推出 org_admin
        org_admin, _ = self.make_account("orgadmin-138", kind="external")
        self.add_membership(org_admin["id"], "org-a", "org_admin")
        targets["orgadmin-138"] = (org_admin, await self.login_as("orgadmin-138"))

        victim, _ = self.make_account("victim-138", kind="internal", role="internal_readonly")
        victim_session = self.store.create_session(victim["id"], "10.0.0.11", "agent")
        before_accounts = sorted(a["id"] for a in self.store.list_accounts())
        before_audit = len(self.auth_events())

        for login, (_, client) in targets.items():
            with self.subTest(role=login):
                for path in (
                    "/api/auth/accounts",
                    f"/api/auth/accounts/{victim['id']}",
                    f"/api/auth/accounts/{victim['id']}/invitations",
                ):
                    res = await client.get(path)
                    self.assertEqual(res.status_code, 403, f"{login} {path}")
                    self.assertEqual(res.json().get("action"), "account.read")
                writes = [
                    ("POST", "/api/auth/accounts", {"login_name": "forbidden-" + login}),
                    ("POST", f"/api/auth/accounts/{victim['id']}/invite", None),
                    ("POST", f"/api/auth/accounts/{victim['id']}/role", {"role": "ops"}),
                    ("POST", f"/api/auth/accounts/{victim['id']}/disable", None),
                    ("POST", f"/api/auth/accounts/{victim['id']}/enable", None),
                    ("POST", f"/api/auth/accounts/{victim['id']}/reset-password", {"admin_password": PASSWORD, "new_password": NEW_PASSWORD}),
                    ("POST", f"/api/auth/accounts/{victim['id']}/reset-link", {}),
                    ("DELETE", f"/api/auth/accounts/{victim['id']}/sessions/{victim_session['id']}", None),
                    ("POST", f"/api/auth/accounts/{victim['id']}/sessions/revoke-all", {}),
                    ("PUT", f"/api/auth/accounts/{victim['id']}/email", {"email": "x@example.com"}),
                ]
                for method, path, body in writes:
                    res = await client.request(method, path, json=body)
                    self.assertEqual(res.status_code, 403, f"{login} {method} {path}")
                    self.assertEqual(res.json().get("action"), "account.write")

        self.assertEqual(sorted(a["id"] for a in self.store.list_accounts()), before_accounts)
        self.assertEqual(len(self.auth_events()), before_audit)
        self.assertEqual(self.store.get_account(victim["id"])["status"], "active")
        self.assertEqual(self.perm.get_role(victim["id"]), "internal_readonly")
        self.assertIsNotNone(self.store.resolve_session(victim_session["token"]))

    async def test_ac4_sensitive_plaintext_absent_from_audit_and_logs(self) -> None:
        login_password = "Sentinel-Login-Pass-138!"
        # 通过 API 开通并接受邀请，收集确认令牌、邀请令牌、会话令牌与重置令牌
        body = {
            "login_name": "sentinel-138",
            "kind": "internal",
            "display_name": "哨兵用户",
            "role": "internal_readonly",
        }
        confirm_token = await preview_token(self.root_client, "account_create", "sentinel-138", body)
        created = await self.root_client.post(
            "/api/auth/accounts", json=body, headers={"X-Confirm-Token": confirm_token},
        )
        self.assertEqual(created.status_code, 200)
        account_id = created.json()["account"]["id"]
        invite_token = created.json()["invite"]["token"]

        invite_headers = await confirm_headers(self.root_client, "account_invite", account_id, {})
        resent = await self.root_client.post(
            f"/api/auth/accounts/{account_id}/invite", headers=invite_headers,
        )
        self.assertEqual(resent.status_code, 200)
        resent_token = resent.json()["invite"]["token"]
        anon = self.new_client()
        accepted = await anon.post(
            "/api/auth/invite/accept",
            json={"token": resent_token, "password": login_password},
        )
        self.assertEqual(accepted.status_code, 200)
        target_client = await self.login_as("sentinel-138", login_password)
        target_cookie = target_client.cookies.get(main.COOKIE_NAME)

        # 重置链接令牌（仅外部启用账号可用）
        ext, _ = self.make_account("sentinel-ext-138", kind="external")
        with mock.patch.multiple(
            password_reset_routes,
            _enqueue_password_reset=mock.Mock(return_value=None),
            _email_channel=mock.Mock(return_value=None),
        ):
            link_res = await self.root_client.post(f"/api/auth/accounts/{ext['id']}/reset-link")
        self.assertEqual(link_res.status_code, 200)
        reset_token = unquote(link_res.json()["link"].split("token=", 1)[1])

        # 管理员重置密码与改角色
        reset_headers = await confirm_headers(
            self.root_client, "account_reset_password", account_id,
            {"admin_password": PASSWORD, "new_password": NEW_PASSWORD},
        )
        reset = await self.root_client.post(
            f"/api/auth/accounts/{account_id}/reset-password",
            json={"admin_password": PASSWORD, "new_password": NEW_PASSWORD}, headers=reset_headers,
        )
        self.assertEqual(reset.status_code, 200)
        role_headers = await confirm_headers(self.root_client, "account_role", account_id, {"role": "ops"})
        role = await self.root_client.post(
            f"/api/auth/accounts/{account_id}/role", json={"role": "ops"}, headers=role_headers,
        )
        self.assertEqual(role.status_code, 200)

        secrets = [
            login_password,
            NEW_PASSWORD,
            PASSWORD,
            confirm_token,
            invite_token,
            resent_token,
            target_cookie,
            reset_token,
        ]
        blob = self.audit_blob()
        logs = self.log_blob()
        for secret in secrets:
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, logs)
        # 审计本身仍含业务事件与脱敏后的改动摘要
        events = [e["event"] for e in self.auth_events()]
        for expected in ("account_created", "invite_issued", "password_reset", "role_changed"):
            self.assertIn(expected, events)


if __name__ == "__main__":
    unittest.main()
