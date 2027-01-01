"""议题 #91：签发密钥时校验默认应用 / 工具引用（管理面接口、对话表单、引用计数与双线一致）。

本文件只放测试与临时库夹具，不改实现。覆盖：
- AC-1：页面与 ChatUI 两线签发默认应用/工具表单字段、校验、key.create 操作一致；密钥列表/详情
  返回默认应用/工具；归属字典 default_key_count 随签发实时增加；明文只在首次应用返回一次；
  敏感操作二次验证不可绕过；
- AC-2：非法形状先被表单校验拒绝（零落库）；网关预览拒绝原因（应用/工具 + 不存在/已停用/跨租户）
  透传到 report.errors，confirm 不可确认、无 change_token、无明文；预览后应用前条目失效时
  整单拒绝、无明文、不落库；
- AC-3：停用字典条目后条目仍留列表并标停用、引用计数含停用/吊销/过期未删行；已签发密钥的
  默认归属展示不受影响；页面与对话字典查询结果一致；
- AC-4：仅缺归属字典能力（无 dictionary_entries 表）的身份库上字典查询提示先迁移，密钥列表仍可读。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write

SECRET_SENTINEL = "agw-test-sentinel-91"
KEY_CREATE_AFTER = {
    "id": "k-91-new",
    "tenant_id": "t1",
    "enabled": True,
    "user_id": "u-on",
    "organization_id": "o-on",
    "team_id": "tm-on",
    "default_application_id": "app-ok",
    "default_tool_id": "tool-ok",
}


def _identity_db(path: Path) -> None:
    past = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
            name TEXT, cost_center TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal',
            login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active'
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
        CREATE TABLE dictionary_entries (
            kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL,
            name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id)
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
            default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT,
            allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("INSERT INTO organizations VALUES ('o-on','t1','internal',1,'研发部','CC-01')")
    conn.execute("INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-on','t1','internal','alice','Alice',1,'active')")
    conn.execute("INSERT INTO organization_memberships VALUES ('u-on','o-on','org_member',1)")
    conn.execute("INSERT INTO teams VALUES ('tm-on','t1','o-on','团队一','team-one','研发',1)")
    conn.execute("INSERT INTO team_memberships VALUES ('tm-on','u-on','admin',1)")
    conn.execute("INSERT INTO projects VALUES ('p-on','t1','tm-on','proj-one','项目一','',1)")
    conn.execute("INSERT INTO agents VALUES ('a-on','t1','Agent 1',1,0)")
    for row in [
        ("application", "app-ok", "t1", "应用一", 1),
        ("application", "app-off", "t1", "停用应用", 0),
        ("application", "app-other", "t2", "他租户应用", 1),
        ("tool", "tool-ok", "t1", "工具一", 1),
        ("tool", "tool-off", "t1", "停用工具", 0),
        ("tool", "tool-other", "t2", "他租户工具", 1),
    ]:
        conn.execute("INSERT INTO dictionary_entries VALUES (?,?,?,?,?)", row)
    keys = [
        ("k-active", 1, 0, None, "agw-act", "app-ok", "tool-ok"),
        ("k-revoked", 0, 0, None, "agw-rev", "app-ok", "tool-ok"),
        ("k-blocked", 1, 1, None, "agw-blk", "app-ok", "tool-ok"),
        ("k-expired", 1, 0, past, "agw-exp", "app-ok", "tool-ok"),
        ("k-null", 1, 0, None, "agw-nul", None, None),
    ]
    for key_id, enabled, blocked, expires_at, prefix, app, tool in keys:
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_application_id, default_tool_id, "
            "expires_at, key_prefix, created_at, blocked, user_id, organization_id, team_id, is_service_account) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (
                key_id, "t1", "hash-" + key_id, enabled, app, tool, expires_at, prefix,
                "2026-12-01T00:00:00Z", blocked, "u-on", "o-on", "tm-on",
            ),
        )
    conn.commit()
    conn.close()


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
            upstream_model TEXT, base_url TEXT, enabled INTEGER
        );
        INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);
        INSERT INTO endpoints VALUES ('e-alpha','deepseek','m-alpha','openai_chat','m-alpha','https://example.invalid',1);
        """
    )
    conn.commit()
    conn.close()


def _usage_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
    )
    conn.commit()
    conn.close()


def _change_report(ok: bool, errors: list[str] | None = None) -> dict:
    return {
        "ok": ok,
        "mode": "plan" if ok else "apply",
        "change_id": "c-91",
        "replayed": False,
        "exit_code": 0 if ok else 2,
        "changes": [
            {
                "op": "key.create",
                "id": "k-91-new",
                "before": None,
                "after": dict(KEY_CREATE_AFTER),
            }
        ]
        if ok
        else [],
        "errors": errors or [],
        "reload_required": False,
    }


class KeyDictionaryRefsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.keys = root / "keys.db"
        self.registry = root / "reg.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perms = PermissionStore(self.admin)
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], "StrongPassw0rd!91")
        self.root_id = account["id"]
        self.perms.set_role(self.root_id, "platform_admin", updated_by="test")
        _identity_db(self.keys)
        _registry_db(self.registry)
        _usage_db(self.usage)
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-91",
        }
        self.run_admin_calls: list[tuple[dict, bool]] = []
        self.plan_code = 0
        self.plan_report = _change_report(True)
        self.apply_code = 0
        self.apply_report = _change_report(True)
        self.apply_secret: str | None = None
        self.write_key_on_apply = True

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.run_admin_calls.append((doc, plan_only))
            if plan_only:
                return self.plan_code, self.plan_report, None, None
            if self.apply_code == 0 and self.write_key_on_apply:
                self._insert_key("k-91-new", "app-ok", "tool-ok")
            return self.apply_code, self.apply_report, None, self.apply_secret

        async def fake_gateway_reload():
            return {"called": True, "ok": True, "detail": None}

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perms),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _insert_key(self, key_id: str, app: str | None, tool: str | None, enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_application_id, "
                "default_tool_id, key_prefix, created_at, user_id, organization_id, team_id, is_service_account) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
                (
                    key_id, "t1", "hash-" + key_id, enabled, app, tool, "agw-new",
                    "2026-12-02T00:00:00Z", "u-on", "o-on", "tm-on",
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _count_keys(self) -> int:
        conn = sqlite3.connect(self.keys)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM virtual_keys").fetchone()[0])
        finally:
            conn.close()

    def _key_row(self, key_id: str) -> dict:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
            return dict(row) if row is not None else {}
        finally:
            conn.close()

    async def _dictionary(self) -> dict[str, dict]:
        response = await self.client.get("/api/dictionary")
        self.assertEqual(response.status_code, 200, response.text)
        return {f"{row['kind']}/{row['id']}": row for row in response.json()["entries"]}

    async def test_signing_with_default_references_adds_dictionary_counts_and_shows_list_detail_and_secret_once(
        self,
    ) -> None:
        entries = await self._dictionary()
        # 引用数按 virtual_keys 非空默认列实时统计：含停用/吊销/封禁/过期但未物理删除的密钥行，空默认列不计
        for kind_id in ("application/app-ok", "tool/tool-ok"):
            self.assertEqual(entries[kind_id]["default_key_count"], 4, kind_id)
        self.assertEqual(entries["application/app-off"]["default_key_count"], 0)
        self.assertEqual(entries["tool/tool-off"]["default_key_count"], 0)
        self.assertEqual(len(entries), 6)
        for row in entries.values():
            self.assertNotIn("tenant_id", row, "字典条目响应不暴露租户内部参数")

        keys = await self.client.get("/api/keys")
        self.assertEqual(keys.status_code, 200, keys.text)
        rows = {row["id"]: row for row in keys.json()["keys"]}
        self.assertEqual(rows["k-active"]["default_application_id"], "app-ok")
        self.assertEqual(rows["k-active"]["default_tool_id"], "tool-ok")
        self.assertEqual(rows["k-revoked"]["default_application_id"], "app-ok")
        self.assertEqual(rows["k-revoked"]["default_tool_id"], "tool-ok")
        self.assertNotIn("key_hash", rows["k-active"])

        detail = await self.client.get("/api/keys/k-active")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["key"]["default_application_id"], "app-ok")
        self.assertEqual(detail.json()["key"]["default_tool_id"], "tool-ok")
        self.assertNotIn("key_hash", detail.json()["key"])

        before_keys = self._count_keys()
        self.plan_report = _change_report(True)
        self.apply_report = _change_report(True)
        self.apply_secret = SECRET_SENTINEL
        planned = await self.client.post(
            "/api/change/plan",
            json={
                "reason": "测试签发默认应用与工具",
                "ops": [
                    {
                        "op": "key.create",
                        "user_id": "u-on",
                        "organization_id": "o-on",
                        "application_id": "app-ok",
                        "tool_id": "tool-ok",
                        "note": "默认归属",
                    }
                ],
            },
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["change_token"])
        self.assertEqual(body["reauth"]["required"], True)
        self.assertEqual(body["reauth"]["ops"], ["key.create"])
        self.assertEqual([item[1] for item in self.run_admin_calls], [True])
        self.assertEqual(self._count_keys(), before_keys, "预览不落库")

        # 二次验证不可绕过：无凭证 / 错误凭证都拒绝且零落库
        token = body["change_token"]
        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(self._count_keys(), before_keys)
        invalid = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": "bad"}
        )
        self.assertEqual(invalid.status_code, 403, invalid.text)
        self.assertEqual(self._count_keys(), before_keys)

        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            main.REAUTH_TTL_SECONDS,
        )
        applied = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        # 明文只在首次成功应用顶层出现一次，报告里没有
        self.assertEqual(json.dumps(applied_body).count(SECRET_SENTINEL), 1)
        self.assertEqual(applied_body["secret"], SECRET_SENTINEL)
        self.assertNotIn("secret", json.dumps(applied_body["report"], ensure_ascii=False))
        self.assertEqual(self._count_keys(), before_keys + 1)

        after_entries = await self._dictionary()
        self.assertEqual(after_entries["application/app-ok"]["default_key_count"], 5)
        self.assertEqual(after_entries["tool/tool-ok"]["default_key_count"], 5)
        after_keys = await self.client.get("/api/keys")
        self.assertEqual(after_keys.status_code, 200, after_keys.text)
        new_row = {row["id"]: row for row in after_keys.json()["keys"]}["k-91-new"]
        self.assertEqual(new_row["default_application_id"], "app-ok")
        self.assertEqual(new_row["default_tool_id"], "tool-ok")
        new_detail = await self.client.get("/api/keys/k-91-new")
        self.assertEqual(new_detail.status_code, 200, new_detail.text)
        self.assertEqual(new_detail.json()["key"]["default_application_id"], "app-ok")
        self.assertEqual(new_detail.json()["key"]["default_tool_id"], "tool-ok")
        row_sql = self._key_row("k-91-new")
        self.assertEqual(row_sql["default_application_id"], "app-ok")
        self.assertEqual(row_sql["default_tool_id"], "tool-ok")

        # 同一变更令牌不可重放，重放不返回明文
        reused = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(reused.status_code, 422, reused.text)
        self.assertNotIn(SECRET_SENTINEL, reused.text)
        self.assertEqual(self._count_keys(), before_keys + 1)

    async def test_chat_key_create_form_and_validation_expose_default_application_and_tool(self) -> None:
        proposed = chat_write.propose(
            "key_create",
            {
                "user_id": "u-on",
                "organization_id": "o-on",
                "application_id": "app-ok",
                "tool_id": "tool-ok",
                "note": "对话签发",
            },
        )
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["prefill"]["application_id"], "app-ok")
        self.assertEqual(proposed["prefill"]["tool_id"], "tool-ok")
        fields = {field["name"]: field for field in proposed["form"]["fields"]}
        self.assertEqual(fields["application_id"]["value"], "app-ok")
        self.assertEqual(fields["tool_id"]["value"], "tool-ok")
        self.assertEqual(proposed["op"], "key.create")
        values = {key: str(value) for key, value in proposed["prefill"].items()}
        self.assertEqual(chat_write.validate_values("key_create", values), [])

        bad_values = {**values, "application_id": "Bad App", "tool_id": "Bad Tool"}
        errors = chat_write.validate_values("key_create", bad_values)
        joined = "；".join(errors)
        self.assertIn("应用编号 非法", joined)
        self.assertIn("工具编号 非法", joined)
        bad_propose = chat_write.propose(
            "key_create",
            {"user_id": "u-on", "organization_id": "o-on", "application_id": "Bad App", "tool_id": "Bad Tool"},
        )
        self.assertFalse(bad_propose["ok"])
        self.assertIn("应用编号 非法", bad_propose.get("error", ""))
        self.assertIn("工具编号 非法", bad_propose.get("error", ""))

        spec = await self.client.get("/api/forms/key_create")
        self.assertEqual(spec.status_code, 200, spec.text)
        spec_fields = {field["name"]: field for field in spec.json()["fields"]}
        self.assertIn("application_id", spec_fields)
        self.assertIn("tool_id", spec_fields)
        self.assertIn("应用", spec_fields["application_id"]["label"])
        self.assertIn("工具", spec_fields["tool_id"]["label"])

        valid = await self.client.post(
            "/api/forms/validate",
            json={"kind": "key_create", "values": values},
        )
        self.assertEqual(valid.status_code, 200, valid.text)
        self.assertEqual(valid.json(), {"ok": True})

        before_keys = self._count_keys()
        rejected = await self.client.post(
            "/api/forms/validate",
            json={"kind": "key_create", "values": bad_values},
        )
        self.assertEqual(rejected.status_code, 422, rejected.text)
        rejected_body = rejected.json()
        self.assertEqual(rejected_body["error"], "form_validation_failed")
        error_fields = {item["field"]: item["message"] for item in rejected_body["errors"]}
        self.assertIn("应用编号 非法", error_fields["application_id"])
        self.assertIn("工具编号 非法", error_fields["tool_id"])
        self.assertEqual(self._count_keys(), before_keys, "非法形状不得落库")
        self.assertEqual(self.run_admin_calls, [], "非法形状在管理面表单校验即拒绝，不调用网关")

        # 对话与页面查询归属字典结果一致：含停用条目、启用状态与引用数
        chat_entries = chat_tools.tool_list_dictionary({})
        self.assertTrue(chat_entries.get("ok"), chat_entries)
        page_entries = await self._dictionary()
        chat_map = {f"{row['kind']}/{row['id']}": row for row in chat_entries["entries"]}
        self.assertEqual(set(chat_map), set(page_entries))
        for key_id, page_row in page_entries.items():
            self.assertEqual(chat_map[key_id]["enabled"], page_row["enabled"], key_id)
            self.assertEqual(chat_map[key_id]["default_key_count"], page_row["default_key_count"], key_id)
            self.assertEqual(chat_map[key_id]["name"], page_row["name"], key_id)
        self.assertFalse(chat_map["application/app-off"]["enabled"])
        self.assertFalse(chat_map["tool/tool-off"]["enabled"])
        self.assertEqual(chat_map["application/app-ok"]["default_key_count"], 4)
        self.assertEqual(chat_map["tool/tool-ok"]["default_key_count"], 4)

    async def test_chat_propose_change_key_form_exposes_default_application_and_tool(self) -> None:
        result = chat_routes.tool_propose_change(
            {
                "kind": "key",
                "user_id": "u-on",
                "organization_id": "o-on",
                "application_id": "app-ok",
                "tool_id": "tool-ok",
            }
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["prefill"].get("application_id"), "app-ok", "propose_change 不应丢弃默认应用")
        self.assertEqual(result["prefill"].get("tool_id"), "tool-ok", "propose_change 不应丢弃默认工具")
        blocks, diagnostics = chat_a2ui.blocks_for_propose_change(result, "p")
        self.assertEqual(diagnostics, [])
        form = blocks[0]
        self.assertEqual(form["action"], "plan_key_create")
        fields = {field["name"]: field for field in form["fields"]}
        self.assertIn("application_id", fields, "ChatUI 的 propose_change 密钥表单应提供默认应用字段")
        self.assertIn("tool_id", fields, "ChatUI 的 propose_change 密钥表单应提供默认工具字段")
        self.assertEqual(fields["application_id"].get("value"), "app-ok")
        self.assertEqual(fields["tool_id"].get("value"), "tool-ok")

    async def test_disabled_dictionary_entry_keeps_existing_key_and_counts_visible_and_marks_entry_disabled(
        self,
    ) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute("UPDATE dictionary_entries SET enabled = 0 WHERE kind = 'application' AND id = 'app-ok'")
            conn.commit()
        finally:
            conn.close()
        entries = await self._dictionary()
        self.assertIn("application/app-ok", entries, "停用不删行，条目仍在列表")
        self.assertFalse(entries["application/app-ok"]["enabled"])
        self.assertEqual(entries["application/app-ok"]["default_key_count"], 4, "停用条目后引用计数不变")

        keys = await self.client.get("/api/keys")
        self.assertEqual(keys.status_code, 200, keys.text)
        rows = {row["id"]: row for row in keys.json()["keys"]}
        self.assertEqual(rows["k-active"]["default_application_id"], "app-ok")
        self.assertEqual(rows["k-active"]["default_tool_id"], "tool-ok")
        self.assertEqual(rows["k-active"]["status"], "active")
        self.assertEqual(rows["k-revoked"]["status"], "revoked")
        self.assertEqual(rows["k-revoked"]["default_application_id"], "app-ok", "吊销未删行仍保留默认归属")
        detail = await self.client.get("/api/keys/k-active")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["key"]["default_application_id"], "app-ok")

        chat_entries = chat_tools.tool_list_dictionary({})
        chat_map = {f"{row['kind']}/{row['id']}": row for row in chat_entries["entries"]}
        self.assertFalse(chat_map["application/app-ok"]["enabled"])
        self.assertEqual(chat_map["application/app-ok"]["default_key_count"], 4)

        conn = sqlite3.connect(self.keys)
        try:
            conn.execute("UPDATE dictionary_entries SET enabled = 1 WHERE kind = 'application' AND id = 'app-ok'")
            conn.commit()
        finally:
            conn.close()
        reenabled = await self._dictionary()
        self.assertTrue(reenabled["application/app-ok"]["enabled"])
        self.assertEqual(reenabled["application/app-ok"]["default_key_count"], 4)

    async def test_preview_rejection_surfaces_application_and_tool_reasons_without_token_or_secret(
        self,
    ) -> None:
        before_keys = self._count_keys()
        self.plan_code = 2
        self.plan_report = _change_report(
            False,
            errors=[
                "应用不在归属字典：app-none（先在归属字典里建好并启用）",
                "工具 tool-other 属于租户 t2，与主体租户 t1 不一致（不能引用）",
                "应用已停用，不能作为新密钥的默认应用：app-off",
            ],
        )
        response = await self.client.post(
            "/api/change/plan",
            json={
                "reason": "测试预览拒绝",
                "ops": [
                    {
                        "op": "key.create",
                        "user_id": "u-on",
                        "organization_id": "o-on",
                        "application_id": "app-off",
                        "tool_id": "tool-other",
                    }
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["report"]["ok"])
        text = "；".join(body["report"]["errors"])
        self.assertIn("应用不在归属字典", text)
        self.assertIn("工具 tool-other 属于租户 t2", text)
        self.assertIn("应用已停用", text)
        self.assertIsNone(body["change_token"], "报告未通过不签发变更令牌")
        self.assertFalse(body["confirm"]["confirmable"])
        self.assertEqual(body["reauth"]["required"], True)
        self.assertNotIn("secret", response.text)
        self.assertEqual([item[1] for item in self.run_admin_calls], [True])
        self.assertEqual(self._count_keys(), before_keys, "预览拒绝不落库")

    async def test_apply_rejection_after_preview_surfaces_error_without_secret_or_key(self) -> None:
        planned = await self.client.post(
            "/api/change/plan",
            json={
                "reason": "测试预览后失效",
                "ops": [
                    {
                        "op": "key.create",
                        "user_id": "u-on",
                        "organization_id": "o-on",
                        "application_id": "app-ok",
                        "tool_id": "tool-ok",
                    }
                ],
            },
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        token = planned.json()["change_token"]
        self.assertTrue(token)
        before_keys = self._count_keys()

        # 预览通过后、应用前条目停用：应用整单拒绝、无明文、零新增密钥
        self.apply_code = 2
        self.apply_report = _change_report(False, errors=["应用已停用，不能作为新密钥的默认应用：app-ok"])
        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            main.REAUTH_TTL_SECONDS,
        )
        applied = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(applied.status_code, 422, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 2)
        self.assertFalse(body["report"]["ok"])
        self.assertIn("应用已停用", "；".join(body["report"]["errors"]))
        self.assertNotIn("secret", body)
        self.assertNotIn(SECRET_SENTINEL, applied.text)
        self.assertEqual(self._count_keys(), before_keys, "应用拒绝不得落库")

    async def test_legacy_store_without_dictionary_table_reports_not_ready_but_keys_remain_readable(
        self,
    ) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute("DROP TABLE dictionary_entries")
            conn.commit()
        finally:
            conn.close()
        dictionary = await self.client.get("/api/dictionary")
        self.assertEqual(dictionary.status_code, 503, dictionary.text)
        self.assertEqual(dictionary.json()["error"], "dictionary_not_ready")
        self.assertIn("admin migrate --keys", dictionary.json()["detail"])
        self.assertIn("dictionary_entries", dictionary.json()["detail"])

        keys = await self.client.get("/api/keys")
        self.assertEqual(keys.status_code, 200, keys.text)
        rows = {row["id"]: row for row in keys.json()["keys"]}
        self.assertEqual(rows["k-active"]["default_application_id"], "app-ok")
        self.assertEqual(rows["k-active"]["default_tool_id"], "tool-ok")
        detail = await self.client.get("/api/keys/k-active")
        self.assertEqual(detail.status_code, 200, detail.text)

        chat_entries = chat_tools.tool_list_dictionary({})
        self.assertFalse(chat_entries.get("ok"))
        self.assertIn("归属字典表", chat_entries.get("error", ""))


if __name__ == "__main__":
    unittest.main()
