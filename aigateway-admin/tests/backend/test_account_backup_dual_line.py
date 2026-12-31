"""议题 #125：账号运维与立即备份双线（ChatUI 表单 + 管理面页面）验收测试。

覆盖 AC-1（账号全生命周期、一次性邀请、重置密码实际口径与账号审计）、
AC-2（立即备份响应报告 / 应用日志 / 权限 / 不写变更与认证事件审计）、
AC-3（非平台管理员拒绝与敏感信息零明文）。

既有实现已满足 AC，本文件为历史能力校准回归；先跑基线通过，再逐条做临时破坏变异并还原。
"""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes
from server.chat import write as chat_write
from tests.backend.confirm_fixture import confirm_headers

PASSWORD = "StrongPassw0rd!"
NEW_PASSWORD = "UniqueResetPassw0rd!987"
ACCOUNT_FORMS = (
    "account_create",
    "account_disable",
    "account_enable",
    "account_role",
    "account_invite",
    "account_reset_password",
)
ACCOUNT_ROUTES = (
    ("post", "/api/auth/accounts", {"login_name": "forbidden.create", "kind": "internal"}),
    ("post", "/api/auth/accounts/{id}/disable", None),
    ("post", "/api/auth/accounts/{id}/enable", None),
    ("post", "/api/auth/accounts/{id}/role", {"role": "ops"}),
    ("post", "/api/auth/accounts/{id}/invite", None),
    ("post", "/api/auth/accounts/{id}/reset-password", {"admin_password": PASSWORD, "new_password": NEW_PASSWORD}),
)


class AccountBackupDualLineBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "registry.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.backup_dir = root / "backups"
        self.backup_dir.mkdir()
        AuthStore(str(self.admin)).initialize()
        self.store = AuthStore(str(self.admin))
        self.perm = PermissionStore(self.admin)
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT,
                source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL,
                ops_json TEXT NOT NULL DEFAULT '[]', category TEXT NOT NULL DEFAULT 'config',
                scope TEXT, detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
            );
            """
        )
        conn.commit()
        conn.close()
        # 临时身份/用量库非空即可，备份接口只检查路径是否配置
        for path in (self.keys, self.usage):
            path.write_bytes(b"")
        root_account, inv = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(inv["token"], PASSWORD)
        self.root_id = root_account["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "BACKUP_DIRS", [self.backup_dir]),
            mock.patch.object(main, "GATEWAY_BIN", ""),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
        ]
        for patcher in self.patches:
            patcher.start()
        self.clients: list[httpx.AsyncClient] = []
        self.client = self._new_client()
        self.assert_status(await self.client.post(
            "/api/auth/login", json={"username": "root", "password": PASSWORD}
        ), 200)

    async def asyncTearDown(self) -> None:
        for client in self.clients:
            await client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _new_client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")
        self.clients.append(client)
        return client

    def assert_status(self, response: httpx.Response, expected: int, label: str = "") -> None:
        self.assertEqual(response.status_code, expected, f"{label} {response.text}")

    async def _login_client(self, name: str, password: str) -> httpx.AsyncClient:
        client = self._new_client()
        response = await client.post("/api/auth/login", json={"username": name, "password": password})
        self.assert_status(response, 200, name)
        return client

    async def _create_account(self, login_name: str, role: str = "internal_readonly") -> dict:
        body = {"login_name": login_name, "kind": "internal", "role": role, "display_name": login_name}
        created = await self.client.post(
            "/api/auth/accounts",
            json=body,
            headers=await confirm_headers(self.client, "account_create", login_name, body),
        )
        self.assert_status(created, 200, login_name)
        return created.json()

    async def _accept_invite(self, token: str, password: str = PASSWORD) -> dict:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as anonymous:
            accepted = await anonymous.post(
                "/api/auth/invite/accept", json={"token": token, "password": password}
            )
            self.assert_status(accepted, 200, "accept invite")
            return accepted.json()


class AccountLifecycleTests(AccountBackupDualLineBase):
    async def test_ac1_account_lifecycle_invite_role_toggle_reset_and_audit(self):
        created = await self._create_account("alice")
        alice_id = created["account"]["id"]
        token1 = created["invite"]["token"]
        self.assertTrue(token1)
        self.assertIn("/accept-invite#token=", created["invite"]["link"])
        self.assertNotIn(token1, json.dumps(created["account"], ensure_ascii=False))
        for secret_key in ("password", "password_hash"):
            self.assertNotIn(secret_key, created["account"])

        # 列表与详情不再下发一次性邀请链接
        listing = await self.client.get("/api/auth/accounts")
        detail = await self.client.get(f"/api/auth/accounts/{alice_id}")
        self.assert_status(listing, 200)
        self.assert_status(detail, 200)
        self.assertNotIn(token1, listing.text)
        self.assertNotIn(token1, detail.text)

        # 重发邀请：旧链接立即失效，新链接可用（一次性）
        reinvite = await self.client.post(
            f"/api/auth/accounts/{alice_id}/invite",
            headers=await confirm_headers(self.client, "account_invite", alice_id),
        )
        self.assert_status(reinvite, 200)
        token2 = reinvite.json()["invite"]["token"]
        self.assertNotEqual(token1, token2)
        old_info = await self.client.post("/api/auth/invite/info", json={"token": token1})
        new_info = await self.client.post("/api/auth/invite/info", json={"token": token2})
        self.assertIs(old_info.json()["valid"], False)
        self.assertIs(new_info.json()["valid"], True)
        accepted = await self._accept_invite(token2)
        self.assertIs(accepted["activated"], True)
        used_info = await self.client.post("/api/auth/invite/info", json={"token": token2})
        self.assertIs(used_info.json()["valid"], False)

        # 停用撤销会话；启用恢复
        alice_client = await self._login_client("alice", PASSWORD)
        self.assert_status(await alice_client.get("/api/auth/session"), 200)
        disabled = await self.client.post(
            f"/api/auth/accounts/{alice_id}/disable",
            headers=await confirm_headers(self.client, "account_disable", alice_id),
        )
        self.assert_status(disabled, 200)
        self.assertEqual(disabled.json()["account"]["status"], "disabled")
        self.assert_status(await alice_client.get("/api/auth/session"), 401, "disabled session")
        enabled = await self.client.post(
            f"/api/auth/accounts/{alice_id}/enable",
            headers=await confirm_headers(self.client, "account_enable", alice_id),
        )
        self.assert_status(enabled, 200)
        self.assertEqual(enabled.json()["account"]["status"], "active")

        # 改角色撤销目标全部会话；最后一位平台超管不可降级
        alice_client2 = await self._login_client("alice", PASSWORD)
        role_changed = await self.client.post(
            f"/api/auth/accounts/{alice_id}/role",
            json={"role": "ops"},
            headers=await confirm_headers(self.client, "account_role", alice_id, {"role": "ops"}),
        )
        self.assert_status(role_changed, 200)
        self.assertEqual(role_changed.json()["before"], "internal_readonly")
        self.assertEqual(role_changed.json()["account"]["role"], "ops")
        self.assertGreaterEqual(role_changed.json()["revoked_sessions"], 1)
        self.assert_status(await alice_client2.get("/api/auth/session"), 401, "role revoked session")
        last_admin = await self.client.post(
            f"/api/auth/accounts/{self.root_id}/role",
            json={"role": "ops"},
            headers=await confirm_headers(self.client, "account_role", self.root_id, {"role": "ops"}),
        )
        self.assert_status(last_admin, 409)
        self.assertEqual(last_admin.json()["error"], "last_platform_admin")

        # 重置密码：管理员当前密码再认证 + 管理员输入的新临时密码，不回显、强改密、撤销会话
        alice_client3 = await self._login_client("alice", PASSWORD)
        wrong_admin = await self.client.post(
            f"/api/auth/accounts/{alice_id}/reset-password",
            json={"admin_password": "wrong-admin-password-123", "new_password": NEW_PASSWORD},
        )
        self.assert_status(wrong_admin, 403)
        self.assertEqual(wrong_admin.json()["error"], "admin_password_invalid")
        reset = await self.client.post(
            f"/api/auth/accounts/{alice_id}/reset-password",
            json={"admin_password": PASSWORD, "new_password": NEW_PASSWORD},
            headers=await confirm_headers(
                self.client, "account_reset_password", alice_id,
                {"admin_password": PASSWORD, "new_password": NEW_PASSWORD},
            ),
        )
        self.assert_status(reset, 200)
        self.assertNotIn(NEW_PASSWORD, reset.text)
        reset_account = reset.json()["account"]
        self.assertIs(reset_account["must_change_password"], True)
        for secret_key in ("password", "password_hash", "new_password"):
            self.assertNotIn(secret_key, reset_account)
        self.assert_status(await alice_client3.get("/api/auth/session"), 401, "reset revoked session")
        alice_client4 = await self._login_client("alice", NEW_PASSWORD)
        session = await alice_client4.get("/api/auth/session")
        self.assert_status(session, 200)
        self.assertIs(session.json()["account"]["must_change_password"], True)
        self.assertNotIn(NEW_PASSWORD, session.text)

        # 账号审计沿用既有账号审计：六类操作都在权限审计里，且无口令 / 邀请 token
        changes = await self.client.get("/api/changes?category=permission&limit=200")
        self.assert_status(changes, 200)
        ops = set()
        for row in changes.json()["changes"]:
            for op in row.get("ops") or []:
                if op.get("id") == "alice":
                    ops.add(op.get("op"))
        self.assertTrue({
            "account.create", "account.invite", "account.disable",
            "account.enable", "account.role", "account.reset_password",
        }.issubset(ops), ops)
        blob = changes.text
        for secret in (token1, token2, PASSWORD, NEW_PASSWORD):
            self.assertNotIn(secret, blob)
        events = await self.client.get("/api/auth/events?limit=200")
        self.assert_status(events, 200)
        for secret in (token1, token2, PASSWORD, NEW_PASSWORD):
            self.assertNotIn(secret, events.text)

        # 账号操作在 ChatUI 走同一组表单与接口：表单只出规格/预填，不含口令或 token
        create_form = chat_write.propose(
            "account_create", {"login_name": "chat-user", "kind": "internal", "role": "ops"}
        )
        self.assertTrue(create_form["ok"], create_form)
        field_names = [field["name"] for field in create_form["form"]["fields"]]
        self.assertEqual(field_names, ["login_name", "kind", "role", "display_name"])
        self.assertNotIn(token1, json.dumps(create_form, ensure_ascii=False))
        for secret in ("password", "admin_password", "new_password", "token"):
            self.assertNotIn(secret, json.dumps(create_form["form"], ensure_ascii=False))
        reset_form = chat_write.propose("account_reset_password", {"id": alice_id})
        self.assertTrue(reset_form["ok"], reset_form)
        self.assertIn("新密码不在对话中显示", reset_form["prefill"]["hint"])
        reset_fields = [field["name"] for field in reset_form["form"]["fields"]]
        self.assertEqual(reset_fields, ["id", "login_name", "status_text", "hint"])
        self.assertNotIn(NEW_PASSWORD, json.dumps(reset_form, ensure_ascii=False))
        self.assertTrue(chat_write.propose("account_disable", {"id": alice_id})["ok"])
        self.assertIn("已经启用", chat_write.propose("account_enable", {"id": alice_id})["error"])
        self.assertTrue(chat_write.propose("account_role", {"id": alice_id, "role": "ops"})["ok"])
        self.assertIn("已激活", chat_write.propose("account_invite", {"id": alice_id})["error"])
        # 平台管理员经对话工具拿到的是表单，不是执行结果
        tool_result = chat_routes.run_tool("propose_account_create", {"login_name": "tool-user"}, role="platform_admin")
        self.assertTrue(tool_result["ok"], tool_result)
        self.assertNotIn("token", json.dumps(tool_result["prefill"], ensure_ascii=False))


class BackupTests(AccountBackupDualLineBase):
    def _backup_counts(self) -> dict[str, int]:
        counts = {}
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            for table in ("admin_auth_events", "admin_changes"):
                try:
                    counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                except sqlite3.Error:
                    counts[table] = 0
        finally:
            conn.close()
        conn = sqlite3.connect(self.registry)
        try:
            counts["registry_admin_changes"] = int(
                conn.execute("SELECT COUNT(*) FROM admin_changes").fetchone()[0]
            )
        finally:
            conn.close()
        return counts

    async def test_ac2_backup_success_failure_logs_report_and_no_audit(self):
        report = {
            "mode": "admin backup",
            "ok": True,
            "exit_code": 0,
            "bundle": "backup-20261230T010203Z",
            "dirs": [str(self.backup_dir)],
            "stores": [
                {
                    "name": "registry",
                    "file": "registry.sqlite",
                    "bytes": 128,
                    "sha256": "a" * 64,
                    "method": "vacuum_into",
                }
            ],
        }
        proc = subprocess.CompletedProcess([], 0, json.dumps(report), "")
        before = self._backup_counts()
        with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
                mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "admin-secret-sentinel-xyz"), \
                mock.patch("server.system.routes.subprocess.run", return_value=proc) as run, \
                self.assertLogs("agw.admin", level="INFO") as logs:
            success = await self.client.post(
                "/api/system/backups", headers=await confirm_headers(self.client, "backup", "backups"),
            )
        self.assert_status(success, 200)
        body = success.json()
        self.assertIs(body["ok"], True)
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(body["report"]["bundle"], "backup-20261230T010203Z")
        self.assertEqual(body["report"]["dirs"], [str(self.backup_dir)])
        self.assertEqual(body["report"]["stores"][0]["name"], "registry")
        self.assertNotIn("admin-secret-sentinel-xyz", success.text)
        for secret_key in ("password", "secret", "token", "credential"):
            self.assertNotIn(secret_key, json.dumps(body["report"], ensure_ascii=False).lower())
        args = run.call_args[0][0]
        self.assertEqual(args[:3], ["/bin/gateway", "admin", "backup"])
        self.assertIn("--backup-dir", args)
        self.assertIn(str(self.backup_dir), args)
        ok_log = " ".join(record.getMessage() for record in logs.records)
        self.assertIn("system.backup ok bundle=backup-20261230T010203Z dirs=1", ok_log)

        # 可控失败：退出码 2 → 422，响应带原因与退出码，日志记 failed code
        failed_proc = subprocess.CompletedProcess(
            [], 2, json.dumps({"ok": False, "error": "backup_dir_not_writable"}), ""
        )
        with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
                mock.patch("server.system.routes.subprocess.run", return_value=failed_proc), \
                self.assertLogs("agw.admin", level="WARNING") as logs:
            failed = await self.client.post(
                "/api/system/backups", headers=await confirm_headers(self.client, "backup", "backups"),
            )
        self.assert_status(failed, 422)
        failed_body = failed.json()
        self.assertEqual(failed_body["error"], "backup_failed")
        self.assertEqual(failed_body["detail"], "backup_dir_not_writable")
        self.assertEqual(failed_body["exit_code"], 2)
        fail_log = " ".join(record.getMessage() for record in logs.records)
        self.assertIn("system.backup failed code=2", fail_log)

        # 其它退出码 → 500，原因回退到 stderr；拉起失败 → 503
        other_proc = subprocess.CompletedProcess([], 1, "not-json", "boom")
        with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
                mock.patch("server.system.routes.subprocess.run", return_value=other_proc), \
                self.assertLogs("agw.admin", level="WARNING") as logs:
            other = await self.client.post(
                "/api/system/backups", headers=await confirm_headers(self.client, "backup", "backups"),
            )
        self.assert_status(other, 500)
        self.assertEqual(other.json()["detail"], "boom")
        self.assertIn("system.backup failed code=1", " ".join(r.getMessage() for r in logs.records))
        with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
                mock.patch("server.system.routes.subprocess.run", side_effect=OSError("spawn failed")), \
                self.assertLogs("agw.admin", level="WARNING") as logs:
            spawn_failed = await self.client.post(
                "/api/system/backups", headers=await confirm_headers(self.client, "backup", "backups"),
            )
        self.assert_status(spawn_failed, 503)
        self.assertEqual(spawn_failed.json()["error"], "backup_failed")
        self.assertIn("admin backup spawn failed: OSError", " ".join(r.getMessage() for r in logs.records))

        # 操作记录以应用日志与当次响应报告为准：不写入备份类变更/认证事件（#235 起成功确认写一条 write_confirmed 确认审计）
        after = self._backup_counts()
        self.assertEqual(
            after["admin_auth_events"], before["admin_auth_events"] + 1,
            "仅成功备份经统一确认层写一条 write_confirmed 审计（失败不写）",
        )
        self.assertEqual(after["admin_changes"], before["admin_changes"])
        self.assertEqual(after["registry_admin_changes"], before["registry_admin_changes"])
        events = await self.client.get("/api/auth/events?limit=200")
        self.assert_status(events, 200)
        self.assertIn("write_confirmed", events.text)
        self.assertNotIn("system.backup", events.text)
        self.assertNotIn("backup_failed", events.text)
        changes = await self.client.get("/api/changes?category=permission&limit=200")
        self.assert_status(changes, 200)
        self.assertNotIn("backup", changes.text)

        # 对话路径：备份表单确认前不出结果，范围说明不提供网页恢复
        form = chat_write.propose("backup", {})
        self.assertTrue(form["ok"], form)
        self.assertIn("恢复只在停机窗口", form["prefill"]["scope"])
        self.assertIn("admin restore", form["prefill"]["scope"])
        self.assertEqual([field["name"] for field in form["form"]["fields"]], ["scope"])
        self.assertTrue(chat_routes.run_tool("propose_backup", {}, role="platform_admin")["ok"])

    async def test_runtime_logging_config_emits_backup_success_without_level_override(self):
        """运行态日志配置回归（修复前真实部署缺 system.backup ok 的根因）。

        不调用 assertLogs（它会把 agw.admin 临时升到 INFO 掩盖默认 WARNING）；直接核对应用启动配置后
        agw.admin 自身允许 INFO、只绑定自己的 stderr 处理器且不向 root 传播，并通过该处理器实际输出
        system.backup ok bundle=... dirs=...，确认不会经 root/uvicorn access 重复打印。
        """
        self.assertEqual(main.logger.name, "agw.admin")
        self.assertLessEqual(main.logger.getEffectiveLevel(), logging.INFO)
        self.assertFalse(main.logger.propagate)
        stream_handlers = [
            handler for handler in main.logger.handlers
            if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
        ]
        self.assertTrue(stream_handlers, "agw.admin 应配置自己的 StreamHandler，而不是依赖 lastResort")
        stream_handler = stream_handlers[0]
        self.assertLessEqual(stream_handler.level, logging.INFO)
        root_level_before = logging.getLogger().level
        access_level_before = logging.getLogger("uvicorn.access").level
        access_handlers_before = list(logging.getLogger("uvicorn.access").handlers)
        report = {
            "mode": "admin backup",
            "ok": True,
            "exit_code": 0,
            "bundle": "backup-20261230T030405Z",
            "dirs": [str(self.backup_dir)],
            "stores": [{"name": "admin", "file": "admin.sqlite", "bytes": 64, "sha256": "c" * 64}],
        }
        proc = subprocess.CompletedProcess([], 0, json.dumps(report), "")
        buffer = io.StringIO()
        original_stream = stream_handler.stream
        stream_handler.setStream(buffer)
        try:
            with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
                    mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "admin-secret-runtime-125"), \
                    mock.patch("server.system.routes.subprocess.run", return_value=proc):
                response = await self.client.post(
                    "/api/system/backups", headers=await confirm_headers(self.client, "backup", "backups"),
                )
        finally:
            stream_handler.setStream(original_stream)
        self.assert_status(response, 200)
        emitted = buffer.getvalue()
        expected = "INFO:     system.backup ok bundle=backup-20261230T030405Z dirs=1"
        self.assertIn(expected, emitted)
        self.assertEqual(emitted.count(expected), 1, emitted)
        self.assertNotIn("admin-secret-runtime-125", emitted)
        self.assertEqual(logging.getLogger().level, root_level_before)
        self.assertEqual(logging.getLogger("uvicorn.access").level, access_level_before)
        self.assertEqual(list(logging.getLogger("uvicorn.access").handlers), access_handlers_before)

    async def test_ac2_ac3_non_platform_admin_denied_and_schemas_filtered(self):
        platform_tools = {
            item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")
        }
        for kind in ACCOUNT_FORMS:
            self.assertIn("propose_" + kind, platform_tools)
        self.assertIn("propose_backup", platform_tools)

        for role in ("ops", "cost_admin", "internal_readonly"):
            login_name = "role-" + role
            created = await self._create_account(login_name, role=role)
            await self._accept_invite(created["invite"]["token"])
            client = await self._login_client(login_name, PASSWORD)
            schemas = {
                item["function"]["name"] for item in chat_routes._tool_schemas(role)
            }
            for kind in ACCOUNT_FORMS:
                self.assertNotIn("propose_" + kind, schemas, (role, kind))
                self.assertFalse(chat_routes._tool_allowed(role, "propose_" + kind, {}), (role, kind))
                denied = chat_routes.run_tool("propose_" + kind, {}, role=role)
                self.assertFalse(denied.get("ok"), (role, kind))
                self.assertIn("权限", denied.get("error", ""), (role, kind))
            self.assertNotIn("propose_backup", schemas, role)
            self.assertFalse(chat_routes._tool_allowed(role, "propose_backup", {}), role)
            denied_backup = chat_routes.run_tool("propose_backup", {}, role=role)
            self.assertFalse(denied_backup.get("ok"), role)
            self.assertIn("权限", denied_backup.get("error", ""), role)

            info = await client.get("/api/chat/info")
            if role in ("ops", "cost_admin", "internal_readonly"):
                self.assert_status(info, 200, role)
                tools = set(info.json()["tools"])
                for kind in ACCOUNT_FORMS:
                    self.assertNotIn("propose_" + kind, tools, (role, kind))
                self.assertNotIn("propose_backup", tools, role)

            account_id = created["account"]["id"]
            for method, path, payload in ACCOUNT_ROUTES:
                target = path.format(id=account_id)
                response = await getattr(client, method)(target, json=payload) if payload is not None else await getattr(client, method)(target)
                self.assert_status(response, 403, f"{role} {target}")
                self.assertEqual(response.json().get("action"), "account.write", (role, target))
            denied_backup_http = await client.post("/api/system/backups")
            self.assert_status(denied_backup_http, 403, role)
            self.assertEqual(denied_backup_http.json().get("action"), "ops.run")
            denied_read = await client.get("/api/auth/accounts")
            self.assert_status(denied_read, 403, role)
            self.assertEqual(denied_read.json().get("action"), "account.read")
        self.assertIsNone(self.store.find_account_by_login("forbidden.create"))


class SensitiveLeakTests(AccountBackupDualLineBase):
    async def test_ac3_sensitive_data_not_persisted_in_logs_or_audit(self):
        created = await self._create_account("bob")
        bob_id = created["account"]["id"]
        token = created["invite"]["token"]
        await self._accept_invite(token)
        await self.client.post(
            f"/api/auth/accounts/{bob_id}/reset-password",
            json={"admin_password": PASSWORD, "new_password": NEW_PASSWORD},
            headers=await confirm_headers(
                self.client, "account_reset_password", bob_id,
                {"admin_password": PASSWORD, "new_password": NEW_PASSWORD},
            ),
        )
        # 重置密码需要已激活账号；上一步应成功
        bob = self.store.get_account(bob_id)
        self.assertIs(bob["must_change_password"], True)

        # 原始库表：账号 / 邀请 / 审计都不存明文 token 或口令
        conn = sqlite3.connect(self.admin)
        rows = []
        for table in ("admin_accounts", "admin_invitations", "admin_auth_events", "chat_turn_logs"):
            rows.extend(conn.execute(f"SELECT * FROM {table}").fetchall())
        conn.close()
        blob = repr(rows)
        for secret in (token, PASSWORD, NEW_PASSWORD):
            self.assertNotIn(secret, blob)

        # 对话路径只落表单建议，不落邀请 token 或口令；历史与日志均无明文
        reset_tool = chat_write.propose("account_reset_password", {"id": bob_id})
        self.assertTrue(reset_tool["ok"], reset_tool)
        log_id = chat_logs.record_turn(
            self.admin,
            conversation_id="conv_125",
            account_id=self.root_id,
            role="platform_admin",
            user_message="帮我重置这个账号的密码",
            answer="请在确认框输入你的当前管理员密码与新临时密码；新密码不在对话中显示，也不进对话与日志。",
            tool_calls=[{
                "name": "propose_account_reset_password",
                "args": {"id": bob_id},
                "ok": True,
                "result": reset_tool,
            }],
            diagnostics=["已生成账号重置密码表单"],
            model="deepseek-flash",
            status="ok",
        )
        self.assertIsInstance(log_id, int)
        turns = chat_logs.list_turns(self.admin, conversation_id="conv_125")
        self.assertEqual(len(turns), 1)
        serialized = json.dumps(turns, ensure_ascii=False)
        for secret in (token, PASSWORD, NEW_PASSWORD):
            self.assertNotIn(secret, serialized)
        messages = chat_logs.conversation_messages(self.admin, "conv_125", account_id=self.root_id)
        self.assertTrue(messages)
        for secret in (token, PASSWORD, NEW_PASSWORD):
            self.assertNotIn(secret, json.dumps(messages, ensure_ascii=False))

        # 若对话内容意外混入带标签的 token / password，落库前按既有脱敏规则替换
        chat_logs.record_turn(
            self.admin,
            conversation_id="conv_125_guard",
            account_id=self.root_id,
            role="platform_admin",
            user_message=f"token={token} password={NEW_PASSWORD}",
            answer=f"token={token} password={NEW_PASSWORD}",
            tool_calls=[{"name": "propose_account_reset_password", "result": {"token": token, "password": NEW_PASSWORD}}],
            diagnostics=[f"token={token}", f"password={NEW_PASSWORD}"],
            model="deepseek-flash",
            status="ok",
        )
        guarded = json.dumps(
            chat_logs.list_turns(self.admin, conversation_id="conv_125_guard"), ensure_ascii=False
        )
        for secret in (token, NEW_PASSWORD):
            self.assertNotIn(secret, guarded)
        self.assertIn("[已脱敏]", guarded)

        # 对话工具与表单结果不携带邀请 token 或密码
        create_form = chat_write.propose("account_create", {"login_name": "no-secret"})
        self.assertNotIn("token", json.dumps(create_form, ensure_ascii=False))
        reset_form = chat_write.propose("account_reset_password", {"id": bob_id})
        self.assertNotIn(NEW_PASSWORD, json.dumps(reset_form, ensure_ascii=False))
        for secret in ("password", "new_password"):
            self.assertNotIn(secret, [f["name"] for f in reset_form["form"]["fields"]])

        # 备份响应与日志不含配置密钥等敏感信息；也不写认证 / 变更审计
        report = {
            "mode": "admin backup",
            "ok": True,
            "exit_code": 0,
            "bundle": "backup-20261230T020304Z",
            "dirs": [str(self.backup_dir)],
            "stores": [{"name": "admin", "file": "admin.sqlite", "bytes": 64, "sha256": "b" * 64}],
        }
        proc = subprocess.CompletedProcess([], 0, json.dumps(report), "")
        before_events = self._raw_auth_event_count()
        with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
                mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "admin-secret-sentinel-xyz"), \
                mock.patch("server.system.routes.subprocess.run", return_value=proc), \
                self.assertLogs("agw.admin", level="INFO") as logs:
            response = await self.client.post(
                "/api/system/backups", headers=await confirm_headers(self.client, "backup", "backups"),
            )
        self.assert_status(response, 200)
        self.assertNotIn("admin-secret-sentinel-xyz", response.text)
        self.assertNotIn("admin-secret-sentinel-xyz", " ".join(r.getMessage() for r in logs.records))
        self.assertEqual(
            self._raw_auth_event_count(), before_events + 1,
            "成功备份经统一确认层写一条 write_confirmed 审计（#235）",
        )
        changes = await self.client.get("/api/changes?category=permission&limit=200")
        self.assert_status(changes, 200)
        self.assertNotIn("backup", changes.text)

    def _raw_auth_event_count(self) -> int:
        conn = sqlite3.connect(self.admin)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM admin_auth_events").fetchone()[0])
        finally:
            conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main()
