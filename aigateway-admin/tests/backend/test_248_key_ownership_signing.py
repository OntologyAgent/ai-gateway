"""议题 #248：按新身份模型四类归属签发密钥（测试方案 docs/test/248-按新身份模型四类归属签发密钥.md）。

本文件只放测试与测试夹具，不改实现。覆盖：
- AC-1 / AC-2：页面与对话四类归属（个人 / 团队成员 / 团队服务账号 / Agent）的平铺字段、
  表单/预填、确认卡字段、列表/详情一致性与组织回退；对话密钥列表 A2UI 归属列与工具说明；
- AC-3：非法归属组合预览拒绝、预览后归属停用应用整单拒绝（零落库、无明文）；
- AC-4：绑定范围管理员本范围成功 / 跨范围拒绝零变化、无密钥写权限角色拒绝、二次验证缺/错/正确与取消零变化。

网关侧真实归属校验（成员关系/项目同团队/Agent/老库缺列）与数据面 401 零上游请求由既有 Rust 测试
`gateway/src/admin_apply/tests/key_ownership_tests.rs`、`gateway/tests/identity.rs`、
`gateway/tests/key_lifecycle.rs` 与测试环境 UAT 验证；本文件用假 `_run_admin` 记录变更文档，
模拟网关契约写回临时身份库与登记库审计，验证管理面路由、权限、二次验证与零变化。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!248"
APPLY_SECRET = "agw-tenant-248-" + "s" * 64


class _NoLimit:
    """测试用二次验证限流器：不累计失败次数、不返回等待时间。"""

    def retry_after(self, client, login_name):
        return None

    def record_failure(self, client, login_name):
        return None

    def clear(self, client, login_name):
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identity_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
            name TEXT, cost_center TEXT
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
            team_alias TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
            PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE dictionary_entries (
            kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT,
            enabled INTEGER NOT NULL, PRIMARY KEY (kind, id)
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT,
            expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
            blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
        );
        """
    )
    for sql in [
        "INSERT INTO organizations VALUES ('o-a','t1','internal',1,'研发部','CC-01')",
        "INSERT INTO organizations VALUES ('o-b','t1','internal',1,'外部合作方','CC-02')",
        "INSERT INTO organizations VALUES ('o-off','t1','internal',0,'停用组织','CC-03')",
        "INSERT INTO organizations VALUES ('o-t2','t2','internal',1,'另一租户','CC-04')",
        "INSERT INTO users VALUES ('u-a','t1','internal','alice','Alice','Alice',1,'active')",
        "INSERT INTO users VALUES ('u-b','t1','internal','bob','Bob','Bob',1,'active')",
        "INSERT INTO users VALUES ('u-off','t1','internal','carol','Carol','Carol',0,'disabled')",
        "INSERT INTO users VALUES ('u-od','t1','internal','dave','Dave','Dave',1,'active')",
        "INSERT INTO users VALUES ('u-a2','t1','internal','erin','Erin','Erin',1,'active')",
        "INSERT INTO users VALUES ('u-t2','t2','internal','frank','Frank','Frank',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u-a','o-a','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u-b','o-b','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u-off','o-a','org_member',0)",
        "INSERT INTO organization_memberships VALUES ('u-od','o-a','org_member',0)",
        "INSERT INTO organization_memberships VALUES ('u-a2','o-a','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u-t2','o-t2','org_member',1)",
        "INSERT INTO teams VALUES ('tm-a','t1','o-a','团队 A','team-a','研发团队',NULL,1)",
        "INSERT INTO teams VALUES ('tm-a2','t1','o-a','团队 A2','team-a2',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm-b','t1','o-b','团队 B','team-b',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm-free','t1',NULL,'独立团队','team-free',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm-off','t1','o-a','停用团队','team-off',NULL,NULL,0)",
        "INSERT INTO teams VALUES ('tm-t2','t2','o-t2','跨租户团队','team-t2',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm-a','u-a','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm-a','u-off','user',0)",
        "INSERT INTO team_memberships VALUES ('tm-a','u-a2','user',0)",
        "INSERT INTO team_memberships VALUES ('tm-a2','u-a','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm-b','u-b','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm-t2','u-t2','admin',1)",
        "INSERT INTO projects VALUES ('p-a','t1','tm-a','proj-a','项目 A',NULL,NULL,1)",
        "INSERT INTO projects VALUES ('p-a-off','t1','tm-a','proj-a-off','停用项目',NULL,NULL,0)",
        "INSERT INTO projects VALUES ('p-b','t1','tm-b','proj-b','项目 B',NULL,NULL,1)",
        "INSERT INTO projects VALUES ('p-t2','t2','tm-t2','proj-t2','项目 T2',NULL,NULL,1)",
        "INSERT INTO agents VALUES ('a-a','t1','Agent A',1,0)",
        "INSERT INTO agents VALUES ('a-off','t1','停用 Agent',0,0)",
        "INSERT INTO agents VALUES ('a-kill','t1','隔离 Agent',1,1)",
        "INSERT INTO agents VALUES ('a-t2','t2','Agent T2',1,0)",
        "INSERT INTO dictionary_entries VALUES ('application','app-a','t1','应用 A',1)",
        "INSERT INTO dictionary_entries VALUES ('tool','tool-a','t1','工具 A',1)",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
            user_id, organization_id, team_id, project_id, agent_id, is_service_account)
            VALUES ('k-personal','t1','hash-personal',1,'agw-per',
            'u-a','o-a',NULL,NULL,NULL,0)""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
            user_id, organization_id, team_id, project_id, agent_id, is_service_account)
            VALUES ('k-member','t1','hash-member',1,'agw-mem',
            'u-a','o-a','tm-a','p-a',NULL,0)""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
            user_id, organization_id, team_id, project_id, agent_id, is_service_account)
            VALUES ('k-sa','t1','hash-sa',1,'agw-san',
            NULL,NULL,'tm-a',NULL,NULL,1)""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
            user_id, organization_id, team_id, project_id, agent_id, is_service_account)
            VALUES ('k-agent','t1','hash-agent',1,'agw-agt',
            NULL,'o-a',NULL,NULL,'a-a',0)""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
            user_id, organization_id, team_id, project_id, agent_id, is_service_account)
            VALUES ('k-team','t1','hash-team',1,'agw-tem',
            NULL,NULL,'tm-a',NULL,NULL,0)""",
    ]:
        conn.execute(sql)
    conn.commit()
    conn.close()


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE admin_changes (
            change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, source_ip TEXT,
            reason TEXT, ops_json TEXT, result TEXT, category TEXT, scope TEXT, detail TEXT,
            changes_json TEXT
        );
        INSERT INTO settings VALUES ('usage.day_offset', '0');
        """
    )
    conn.commit()
    conn.close()


class KeyOwnershipSigningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage-missing.db"
        _identity_db(self.keys)
        _registry_db(self.registry)

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perms = PermissionStore(self.admin)
        self.root_id = self._account("root", "internal", "platform_admin")
        self.orgadmin_id = self._account("orgadmin", "external")
        self.teamlead_id = self._account("teamlead", "external")
        self.ops_id = self._account("opsuser", "internal", "ops")
        self.cost_id = self._account("costuser", "internal", "cost_admin")
        self.readonly_id = self._account("readuser", "internal", "internal_readonly")
        self.member_id = self._account("memberuser", "external", "internal_member")

        conn = sqlite3.connect(self.keys)
        conn.executemany(
            "INSERT OR REPLACE INTO organization_memberships VALUES (?,?,?,?)",
            [
                (self.orgadmin_id, "o-a", "org_admin", 1),
                (self.teamlead_id, "o-a", "org_member", 1),
                (self.member_id, "o-a", "org_member", 1),
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships VALUES ('tm-a', ?, 'admin', 1)",
            (self.teamlead_id,),
        )
        conn.commit()
        conn.close()

        self.plans: dict = {}
        self.admin_calls: list[dict] = []
        self.plan_errors: list[str] = []
        self.apply_errors: list[str] = []
        self.ctx = self._ctx(self.root_id)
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
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            mock.patch.object(main, "_run_admin", side_effect=self._fake_run_admin),
            mock.patch.object(main, "_gateway_reload", new=mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(main, "_REAUTH_LIMITER", _NoLimit()),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    # ── 夹具 ──────────────────────────────────────────────────────────────

    def _account(self, login: str, kind: str, role: str | None = None) -> str:
        acc, invite = self.store.create_account(login, kind, login, created_by=None)
        if invite is not None:
            self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perms.set_role(acc["id"], role, updated_by="test")
        return acc["id"]

    def _ctx(self, account_id: str) -> dict:
        account = self.store.get_account(account_id)
        return {
            "account_id": account_id,
            "login_name": account["login_name"],
            "display_name": account["display_name"],
            "kind": account["kind"],
            "session_id": "sess-" + account_id,
        }

    def _role_of(self, account_id=None):
        if not account_id:
            return None
        stored = self.perms.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "internal_member", "machine"):
            return stored
        derived = bindings.derived_org_role(main, account_id)
        return derived if derived is not None else stored

    def _change_for(self, doc: dict, op: dict, index: int) -> dict:
        change_id = str(doc.get("change_id") or "c_unknown")
        key_id = str(op.get("id") or ("vk_" + change_id[-8:] + "%02d" % index))
        after: dict = {"id": key_id, "tenant_id": "t1", "enabled": True}
        for field in (
            "user_id", "organization_id", "team_id", "agent_id", "note",
            "default_application_id", "default_tool_id", "key_alias",
        ):
            if op.get(field):
                after[field] = op[field]
        if op.get("project_id"):
            after["owner_project_id"] = op["project_id"]
            after["default_project_id"] = op["project_id"]
        if op.get("service_account"):
            after["service_account"] = True
        return {"op": "key.create", "id": key_id, "before": None, "after": after}

    def _persist_key(self, doc: dict, op: dict, key_id: str) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, created_at, "
                "user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key_id,
                    "t1",
                    "test-hash-" + key_id,
                    1,
                    "agw-test",
                    _now_iso(),
                    op.get("user_id"),
                    op.get("organization_id"),
                    op.get("team_id"),
                    op.get("project_id"),
                    op.get("agent_id"),
                    1 if op.get("service_account") else 0,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _persist_audit(self, doc: dict, changes: list[dict]) -> None:
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, "
                "reason, ops_json, result, category, scope, detail, changes_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    doc.get("change_id"),
                    "hash-" + str(doc.get("change_id")),
                    _now_iso(),
                    doc.get("actor") or "",
                    doc.get("source_ip") or "",
                    doc.get("reason") or "",
                    json.dumps(doc.get("ops") or [], ensure_ascii=False),
                    "applied",
                    "key",
                    "",
                    "",
                    json.dumps(changes, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    async def _fake_run_admin(self, doc: dict, plan_only: bool):
        self.admin_calls.append({"plan": bool(plan_only), "doc": json.loads(json.dumps(doc, ensure_ascii=False))})
        ops = doc.get("ops") or []
        if plan_only:
            if self.plan_errors:
                return 2, {
                    "ok": False, "mode": "plan", "change_id": doc.get("change_id"), "replayed": False,
                    "exit_code": 2, "changes": [], "errors": list(self.plan_errors), "reload_required": False,
                }, "rejected", None
            changes = [self._change_for(doc, op, index) for index, op in enumerate(ops) if isinstance(op, dict)]
            return 0, {
                "ok": True, "mode": "plan", "change_id": doc.get("change_id"), "replayed": False,
                "exit_code": 0, "changes": changes, "errors": [], "reload_required": False,
            }, None, None
        if self.apply_errors:
            return 2, {
                "ok": False, "mode": "apply", "change_id": doc.get("change_id"), "replayed": False,
                "exit_code": 2, "changes": [], "errors": list(self.apply_errors), "reload_required": False,
            }, "rejected", None
        changes: list[dict] = []
        secret = None
        for index, op in enumerate(ops):
            if isinstance(op, dict) and op.get("op") == "key.create":
                change = self._change_for(doc, op, index)
                changes.append({"op": "key.create", "id": change["id"]})
                self._persist_key(doc, op, change["id"])
                if secret is None:
                    secret = APPLY_SECRET
        self._persist_audit(doc, changes)
        return 0, {
            "ok": True, "mode": "apply", "change_id": doc.get("change_id"), "replayed": False,
            "exit_code": 0, "changes": changes, "errors": [], "reload_required": False,
        }, None, secret

    def _key_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(
                "SELECT id, user_id, organization_id, team_id, project_id, agent_id, is_service_account "
                "FROM virtual_keys ORDER BY id"
            ).fetchall()]
        finally:
            conn.close()

    def _audit_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(
                "SELECT change_id, actor, ops_json, result, category FROM admin_changes ORDER BY rowid"
            ).fetchall()]
        finally:
            conn.close()

    async def _plan(self, ops: list[dict]):
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": "测试签发"})

    async def _apply(self, token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else {}
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    async def _proof(self, token: str, password: str = PASSWORD):
        return await self.client.post("/api/auth/reauth", json={"change_token": token, "password": password})

    # ── AC-1 / AC-2：四类归属表单、列表详情与 A2UI 呈现 ─────────────────────

    async def test_ac2_chat_key_create_form_supports_four_ownership_and_checkbox_true_false(self):
        before = self._key_rows()
        combos = [
            {"user_id": "u-a", "organization_id": "o-a"},
            {"user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-a"},
            {"team_id": "tm-a", "service_account": True},
            {"agent_id": "a-a", "organization_id": "o-a"},
        ]
        for args in combos:
            proposed = chat_write.propose("key_create", args)
            self.assertTrue(proposed["ok"], proposed)
            names = [field["name"] for field in proposed["form"]["fields"]]
            for field in ("user_id", "team_id", "organization_id", "agent_id", "service_account", "project_id"):
                self.assertIn(field, names)
            self.assertNotIn("grant_type", names, "对话线保持平铺字段，不新增 grant_type")
            checkbox = next(field for field in proposed["form"]["fields"] if field["name"] == "service_account")
            expected_checkbox = "true" if args.get("service_account") else "false"
            self.assertEqual(checkbox["value"], expected_checkbox, args)
            self.assertEqual(proposed["prefill"]["service_account"], "1" if args.get("service_account") else "0")

        for raw, expected in [(True, "1"), ("1", "1"), ("true", "1"), ("on", "1"), (False, "0"), ("0", "0"), ("false", "0")]:
            proposed = chat_write.propose("key_create", {"team_id": "tm-a", "service_account": raw})
            self.assertTrue(proposed["ok"], raw)
            self.assertEqual(proposed["prefill"]["service_account"], expected, raw)

        rejected = chat_write.propose("key_create", {})
        self.assertFalse(rejected["ok"])
        self.assertIn("user_id / team_id / agent_id 之一", rejected["error"])

        missing_owner = chat_write.validate_values(
            "key_create",
            {"user_id": "", "team_id": "", "agent_id": "", "organization_id": "o-a"},
        )
        self.assertTrue(
            any("密钥必须至少给用户编号 / 团队编号 / Agent 编号之一" in message for message in missing_owner),
            missing_owner,
        )

        for args in combos:
            errors = chat_write.validate_values(
                "key_create",
                {
                    "user_id": args.get("user_id", ""),
                    "team_id": args.get("team_id", ""),
                    "organization_id": args.get("organization_id", ""),
                    "agent_id": args.get("agent_id", ""),
                    "service_account": "true" if args.get("service_account") else "false",
                    "project_id": args.get("project_id", ""),
                },
            )
            self.assertEqual(errors, [], args)

        schema = next(item for item in chat_write.declarations() if item["name"] == "propose_key_create")
        self.assertNotIn("grant_type", schema["properties"])
        for field in ("user_id", "team_id", "organization_id", "agent_id"):
            self.assertIn(field, schema["properties"])
        self.assertEqual(self._key_rows(), before, "出表单不写库")

    async def test_ac2_chat_list_keys_matches_page_api_ownership_fields_and_org_fallback(self):
        listed = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(listed["ok"], listed)
        by_id = {row["id"]: row for row in listed["keys"]}
        self.assertEqual(set(by_id), {"k-personal", "k-member", "k-sa", "k-agent", "k-team"})
        self.assertEqual(by_id["k-personal"]["user_id"], "u-a")
        self.assertEqual(by_id["k-personal"]["org_id"], "o-a")
        self.assertIsNone(by_id["k-personal"]["team_id"])
        self.assertEqual(by_id["k-sa"]["team_id"], "tm-a")
        self.assertIsNone(by_id["k-sa"]["user_id"])
        self.assertTrue(by_id["k-sa"]["is_service_account"])
        self.assertEqual(by_id["k-sa"]["org_id"], "o-a", "服务账号组织由团队带出")
        self.assertFalse(by_id["k-team"]["is_service_account"])
        self.assertEqual(by_id["k-team"]["org_id"], "o-a", "纯团队组合仍按团队归属列出")
        self.assertEqual(by_id["k-agent"]["agent_id"], "a-a")
        self.assertEqual(by_id["k-member"]["project_id"], "p-a")
        for row in listed["keys"]:
            for field in (
                "user_id", "team_id", "project_id", "agent_id", "is_service_account",
                "org_id", "status", "expires_at",
            ):
                self.assertIn(field, row)
            self.assertNotIn("key_hash", row)
        self.assertNotIn(APPLY_SECRET, json.dumps(listed, ensure_ascii=False))

        page = await self.client.get("/api/keys")
        self.assertEqual(page.status_code, 200, page.text)
        page_by_id = {row["id"]: row for row in page.json()["keys"]}
        for key_id, chat_row in by_id.items():
            page_row = page_by_id[key_id]
            for field in ("user_id", "team_id", "project_id", "agent_id", "is_service_account", "org_id", "status", "expires_at"):
                self.assertEqual(chat_row[field], page_row[field], (key_id, field))
        self.assertIsNone(page_by_id["k-sa"]["organization_id"])
        self.assertEqual(page_by_id["k-sa"]["org_id"], "o-a", "列表接口返回 COALESCE(organization_id, team.organization_id)")

        detail = await self.client.get("/api/keys/k-sa")
        self.assertEqual(detail.status_code, 200, detail.text)
        key = detail.json()["key"] if "key" in detail.json() else detail.json()
        self.assertTrue(key["is_service_account"])
        self.assertIsNone(key["user_id"])
        self.assertEqual(key["team_id"], "tm-a")
        self.assertIsNone(key["organization_id"])
        self.assertEqual(key["org_id"], "o-a")

    async def test_ac2_chat_list_keys_a2ui_shows_ownership_columns_and_tool_summary(self):
        listed = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(listed["ok"], listed)
        blocks, _diagnostics = chat_a2ui.blocks_for_tool("list_keys", listed, "p")
        table = next(block for block in blocks if block.get("component") == "Table")
        columns = table["columns"]
        rows = table["rows"]
        self.assertNotIn("主体", columns, "A2UI 密钥列表替掉旧词「主体」")
        # #144 已审设计（含产品总监确认 8274511409）：A2UI list_keys 表格五列，不再输出旧九列/组织列。
        # #144 五列 + #98「默认归属」+ #247（C-1/C-12）新列「创建时间、备注」并定序：
        # 密钥、归属类型与对象、状态、近况、创建时间、到期、默认归属、备注。
        self.assertEqual(
            columns,
            ["密钥", "归属类型与对象", "状态", "近况", "创建时间", "到期", "默认归属", "备注"],
        )
        self.assertNotIn("组织", columns)
        col = {name: index for index, name in enumerate(columns)}
        self.assertEqual(len(rows), len(listed["keys"]))
        # #247：密钥列合并别名后为「前缀…（别名）」/「前缀…」，按省略号前的前缀定位行。
        by_prefix = {str(row[col["密钥"]]).split("…", 1)[0]: row for row in rows}
        expected_object = {
            "agw-per": ("个人", "u-a"),
            "agw-mem": ("团队成员", "u-a"),
            "agw-san": ("服务账号（无持有人）", None),
            "agw-agt": ("Agent", "a-a"),
            "agw-tem": ("团队", "tm-a"),
        }
        for prefix, (label, object_id) in expected_object.items():
            self.assertIn(prefix, by_prefix, prefix)
            value = str(by_prefix[prefix][col["归属类型与对象"]])
            self.assertIn(label, value, (prefix, value))
            if object_id:
                self.assertIn(object_id, value, (prefix, value))
            self.assertTrue(str(by_prefix[prefix][col["状态"]]).strip())
            self.assertTrue(str(by_prefix[prefix][col["到期"]]).strip())

        summary = next(item["summary"] for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        self.assertNotIn("主体", summary, "工具说明替掉旧词「主体」")
        self.assertIn("归属类型", summary)
        for word in ("用户", "团队", "项目", "Agent"):
            self.assertIn(word, summary, summary)
        for hint in ("50", "页面", "完整列表"):
            self.assertIn(hint, summary, "既有条数上限与回页面核对提示不回归")

    async def test_ac1_ac2_plan_exposes_ownership_fields_confirm_and_impact(self):
        self.ctx = self._ctx(self.root_id)
        cases = [
            (
                {"op": "key.create", "user_id": "u-a", "organization_id": "o-a"},
                {"user_id": "u-a", "organization_id": "o-a"},
                "u-a",
                {"o-a"},
            ),
            (
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-a"},
                {"user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "owner_project_id": "p-a"},
                "u-a",
                {"o-a"},
            ),
            (
                {"op": "key.create", "team_id": "tm-a", "service_account": True},
                {"team_id": "tm-a", "service_account": True},
                "tm-a",
                {"o-a"},
            ),
            (
                {"op": "key.create", "agent_id": "a-a", "organization_id": "o-a"},
                {"agent_id": "a-a", "organization_id": "o-a"},
                "a-a",
                {"o-a"},
            ),
        ]
        for op, expected_after, expected_subject, expected_orgs in cases:
            self.plans.clear()
            response = await self._plan([op])
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertTrue(body["report"]["ok"], body)
            self.assertTrue(body["change_token"])
            self.assertTrue(body["reauth"]["required"])
            self.assertEqual(body["confirm"]["reload"], "不需要重载")
            after = body["report"]["changes"][0]["after"]
            for field, value in expected_after.items():
                self.assertEqual(after.get(field), value, (op, field))
            self.assertNotIn("key_hash", after)
            self.assertNotIn("secret", after)
            self.assertTrue(body["impact"]["available"], body["impact"])
            self.assertEqual(body["impact"]["key_ops"][0]["subject_id"], expected_subject)
            self.assertEqual({item["org_id"] for item in body["impact"]["organizations"]}, expected_orgs)
            self.assertNotIn(APPLY_SECRET, response.text)
            self.assertNotIn("secret", body)
        before_keys = self._key_rows()
        before_audit = self._audit_rows()
        self.plans.clear()
        response = await self._plan([{"op": "key.create", "team_id": "tm-a", "service_account": True}])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._key_rows(), before_keys, "只有预览不落库")
        self.assertEqual(self._audit_rows(), before_audit, "只有预览不写审计")

    # ── AC-4：绑定范围权限与二次验证 ─────────────────────────────────────

    async def test_ac4_org_admin_scope_success_and_cross_scope_rejected_zero_change(self):
        self.ctx = self._ctx(self.orgadmin_id)
        allowed = [
            {"op": "key.create", "user_id": "u-a", "organization_id": "o-a"},
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.create", "agent_id": "a-a", "organization_id": "o-a"},
            {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-a"},
        ]
        for op in allowed:
            self.plans.clear()
            response = await self._plan([op])
            self.assertEqual(response.status_code, 200, f"{op}: {response.text}")
            self.assertTrue(response.json()["report"]["ok"], response.json())

        self.plans.clear()
        self.admin_calls.clear()
        keys_before = self._key_rows()
        audit_before = self._audit_rows()
        planned = await self._plan([allowed[1]])
        self.assertEqual(planned.status_code, 200, planned.text)
        token = planned.json()["change_token"]
        proof_resp = await self._proof(token)
        self.assertEqual(proof_resp.status_code, 200, proof_resp.text)
        applied = await self._apply(token, proof_resp.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertEqual(body.get("secret"), APPLY_SECRET, "成功签发顶层返回一次性明文")
        self.assertNotIn(APPLY_SECRET, json.dumps(body.get("report"), ensure_ascii=False))
        self.assertEqual(body["report"]["changes"][0]["op"], "key.create")
        keys_after = self._key_rows()
        self.assertEqual(len(keys_after), len(keys_before) + 1)
        new_row = next(row for row in keys_after if row["id"] not in {item["id"] for item in keys_before})
        self.assertEqual(new_row["team_id"], "tm-a")
        self.assertEqual(new_row["user_id"], None)
        self.assertEqual(new_row["is_service_account"], 1)
        audit_after = self._audit_rows()
        self.assertEqual(len(audit_after), len(audit_before) + 1)
        audit = audit_after[-1]
        self.assertEqual(audit["actor"], self.orgadmin_id)
        self.assertEqual(audit["result"], "applied")
        self.assertIn("key.create", audit["ops_json"])
        self.assertNotIn(APPLY_SECRET, json.dumps(audit, ensure_ascii=False))

        replay = await self._apply(token, proof_resp.json()["reauth_token"])
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertNotIn("secret", replay.json())
        self.assertEqual(self._key_rows(), keys_after)
        self.assertEqual(self._audit_rows(), audit_after)

        denied_ops = [
            {"op": "key.create", "team_id": "tm-b", "service_account": True},
            {"op": "key.create", "team_id": "tm-b", "project_id": "p-b", "service_account": True},
            {"op": "key.create", "user_id": "u-b", "organization_id": "o-b"},
            {"op": "key.create", "user_id": "u-a", "organization_id": "o-b"},
            {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-b"},
            {"op": "key.create", "agent_id": "a-a", "organization_id": "o-b"},
            {"op": "key.create", "user_id": "u-a"},
        ]
        calls_before = len(self.admin_calls)
        for op in denied_ops:
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, f"{op}: {response.text}")
            self.assertNotIn(APPLY_SECRET, response.text)
        self.assertEqual(len(self.admin_calls), calls_before, "跨范围在计划前被拒，不调网关")
        self.assertEqual(self._key_rows(), keys_after)
        self.assertEqual(self._audit_rows(), audit_after)

    async def test_ac4_team_admin_scope_success_and_cross_team_rejected_zero_change(self):
        self.ctx = self._ctx(self.teamlead_id)
        allowed = [
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-a"},
        ]
        for op in allowed:
            self.plans.clear()
            response = await self._plan([op])
            self.assertEqual(response.status_code, 200, f"{op}: {response.text}")

        self.plans.clear()
        keys_before = self._key_rows()
        audit_before = self._audit_rows()
        planned = await self._plan([allowed[0]])
        self.assertEqual(planned.status_code, 200, planned.text)
        token = planned.json()["change_token"]
        proof_resp = await self._proof(token)
        self.assertEqual(proof_resp.status_code, 200, proof_resp.text)
        applied = await self._apply(token, proof_resp.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json().get("secret"), APPLY_SECRET)
        keys_after = self._key_rows()
        self.assertEqual(len(keys_after), len(keys_before) + 1)
        new_row = next(row for row in keys_after if row["id"] not in {item["id"] for item in keys_before})
        self.assertEqual(new_row["team_id"], "tm-a")
        self.assertEqual(new_row["user_id"], None)
        self.assertEqual(new_row["is_service_account"], 1)
        audit_after = self._audit_rows()
        self.assertEqual(len(audit_after), len(audit_before) + 1)
        self.assertEqual(audit_after[-1]["actor"], self.teamlead_id)

        denied_ops = [
            {"op": "key.create", "team_id": "tm-b", "service_account": True},
            {"op": "key.create", "team_id": "tm-b", "project_id": "p-b", "service_account": True},
            {"op": "key.create", "user_id": "u-b", "team_id": "tm-b", "organization_id": "o-b"},
            {"op": "key.create", "user_id": "u-a"},
            {"op": "key.create", "agent_id": "a-a", "organization_id": "o-a"},
            {"op": "key.create", "team_id": "tm-a", "organization_id": "o-b", "service_account": True},
        ]
        calls_before = len(self.admin_calls)
        for op in denied_ops:
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, f"{op}: {response.text}")
        self.assertEqual(len(self.admin_calls), calls_before, "跨团队在计划前被拒，不调网关")
        self.assertEqual(self._key_rows(), keys_after)
        self.assertEqual(self._audit_rows(), audit_after)

        # #101 Q2 收紧：团队管理员带本团队 + 他团队项目，管理面目标范围前置校验直接拒绝固定文案，
        # 不再放行到网关；他团队项目与不存在项目同 403 同响应体（不泄露存在性，零变化）。
        # 网关项目团队校验仍由 Rust 测试与平台超管路径覆盖。
        denied_row = main._check_ops_permission(
            self.ctx,
            [{"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-b"}],
        )
        self.assertIsNotNone(denied_row, "团队管理员带他团队项目应在管理面被拒")
        self.assertEqual(denied_row.status_code, 403)
        denied_body = json.loads(denied_row.body)
        self.assertEqual(
            (denied_body.get("error"), denied_body.get("reason"), denied_body.get("action"), denied_body.get("message")),
            ("forbidden", "out_of_scope", "key.write", "项目不存在或不属于所选团队。"),
        )
        ghost_row = main._check_ops_permission(
            self.ctx,
            [{"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-ghost-248"}],
        )
        self.assertIsNotNone(ghost_row)
        self.assertEqual(ghost_row.status_code, 403)
        self.assertEqual(json.loads(ghost_row.body), denied_body, "他团队项目与不存在项目同 403 同响应体")
        self.assertNotIn("p-b", json.dumps(denied_body, ensure_ascii=False))
        self.assertEqual(self._key_rows(), keys_after)
        self.assertEqual(self._audit_rows(), audit_after)

    async def test_ac4_no_key_write_roles_rejected_zero_change(self):
        keys_before = self._key_rows()
        audit_before = self._audit_rows()
        calls_before = len(self.admin_calls)
        op = {"op": "key.create", "user_id": "u-a", "organization_id": "o-a"}
        for account_id in (self.ops_id, self.cost_id, self.readonly_id, self.member_id):
            self.ctx = self._ctx(account_id)
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, f"{account_id}: {response.text}")
            self.assertNotIn(APPLY_SECRET, response.text)
        self.assertEqual(len(self.admin_calls), calls_before, "无密钥写权限在计划前被拒，不调网关")
        self.assertEqual(self._key_rows(), keys_before)
        self.assertEqual(self._audit_rows(), audit_before)

    async def test_ac4_reauth_missing_wrong_correct_cancel_zero_change(self):
        self.ctx = self._ctx(self.root_id)
        keys_before = self._key_rows()
        audit_before = self._audit_rows()
        op = {"op": "key.create", "team_id": "tm-a", "service_account": True}
        planned = await self._plan([op])
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        token = body["change_token"]
        self.assertTrue(token)
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["key.create"])
        self.assertNotIn(APPLY_SECRET, planned.text)
        self.assertEqual(len(self.admin_calls), 1)
        self.assertTrue(self.admin_calls[0]["plan"])
        self.assertEqual(self._key_rows(), keys_before)
        self.assertEqual(self._audit_rows(), audit_before)

        # 取消：不调用 apply，零变化
        self.assertEqual(self._key_rows(), keys_before)
        self.assertEqual(self._audit_rows(), audit_before)
        self.assertEqual(sum(1 for call in self.admin_calls if not call["plan"]), 0)

        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["ops"], ["key.create"])
        self.assertNotIn("secret", missing.json())
        self.assertEqual(sum(1 for call in self.admin_calls if not call["plan"]), 0, "缺二次验证不调网关")
        self.assertEqual(self._key_rows(), keys_before)
        self.assertEqual(self._audit_rows(), audit_before)

        bad_token = await self._apply(token, "bad-proof-248")
        self.assertEqual(bad_token.status_code, 403, bad_token.text)
        self.assertEqual(bad_token.json()["error"], "reauth_invalid")
        self.assertNotIn("secret", bad_token.json())
        self.assertEqual(sum(1 for call in self.admin_calls if not call["plan"]), 0)
        self.assertEqual(self._key_rows(), keys_before)
        self.assertEqual(self._audit_rows(), audit_before)

        wrong_password = await self._proof(token, "WrongPassword248!")
        self.assertEqual(wrong_password.status_code, 401, wrong_password.text)
        self.assertNotIn(PASSWORD, wrong_password.text)
        self.assertEqual(sum(1 for call in self.admin_calls if not call["plan"]), 0)
        self.assertEqual(self._key_rows(), keys_before)
        self.assertEqual(self._audit_rows(), audit_before)

        proof_resp = await self._proof(token)
        self.assertEqual(proof_resp.status_code, 200, proof_resp.text)
        proof_body = proof_resp.json()
        self.assertNotIn(PASSWORD, proof_resp.text)
        proof = proof_body["reauth_token"]
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body.get("secret"), APPLY_SECRET, "正确二次验证后签发成功并返回一次性明文")
        self.assertNotIn(APPLY_SECRET, json.dumps(applied_body.get("report"), ensure_ascii=False))
        self.assertEqual(applied_body["report"]["ok"], True)
        self.assertEqual(sum(1 for call in self.admin_calls if call["plan"]), 1, "apply 不再调 plan")
        self.assertEqual(sum(1 for call in self.admin_calls if not call["plan"]), 1)
        keys_after = self._key_rows()
        self.assertEqual(len(keys_after), len(keys_before) + 1)
        new_row = next(row for row in keys_after if row["id"] not in {item["id"] for item in keys_before})
        self.assertEqual(new_row["team_id"], "tm-a")
        self.assertTrue(new_row["is_service_account"])
        self.assertIsNone(new_row["user_id"])
        audit_after = self._audit_rows()
        self.assertEqual(len(audit_after), len(audit_before) + 1)
        self.assertEqual(audit_after[-1]["actor"], self.root_id)
        self.assertEqual(audit_after[-1]["result"], "applied")
        self.assertNotIn(APPLY_SECRET, json.dumps(audit_after, ensure_ascii=False))

        # 同一计划与凭证明文不能重放
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertNotIn("secret", replay.json())
        self.assertEqual(self._key_rows(), keys_after)
        self.assertEqual(self._audit_rows(), audit_after)

        # 团队服务账号未显式填组织：列表接口组织回退到团队组织（页面列表据此展示）
        page = await self.client.get("/api/keys")
        self.assertEqual(page.status_code, 200, page.text)
        listed = next(row for row in page.json()["keys"] if row["id"] == new_row["id"])
        self.assertIsNone(listed["organization_id"])
        self.assertEqual(listed["org_id"], "o-a")

    # ── AC-3：非法归属预览拒绝、预览后停用应用整单拒绝 ─────────────────────

    async def test_ac3_illegal_ownership_preview_rejected_zero_persistence_no_secret(self):
        self.ctx = self._ctx(self.root_id)
        keys_before = self._key_rows()
        audit_before = self._audit_rows()
        cases = [
            (
                "service_with_user",
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "service_account": True},
                "服务账号密钥必须指定 team_id，且 user_id 必须为空",
            ),
            (
                "service_without_team",
                {"op": "key.create", "organization_id": "o-a", "service_account": True},
                "服务账号密钥必须指定 team_id",
            ),
            (
                "agent_missing_org",
                {"op": "key.create", "agent_id": "a-a"},
                "密钥缺少有效组织",
            ),
            (
                "personal_with_project",
                {"op": "key.create", "user_id": "u-a", "organization_id": "o-a", "project_id": "p-a"},
                "密钥指定了项目时必须有 team_id",
            ),
            (
                "agent_with_project",
                {"op": "key.create", "agent_id": "a-a", "organization_id": "o-a", "project_id": "p-a"},
                "密钥指定了项目时必须有 team_id",
            ),
            (
                "project_other_team",
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-b"},
                "与密钥团队 tm-a 不一致",
            ),
            (
                "project_disabled",
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-a-off"},
                "项目已停用",
            ),
            (
                "user_disabled",
                {"op": "key.create", "user_id": "u-off", "organization_id": "o-a"},
                "用户已停用",
            ),
            (
                "org_membership_disabled",
                {"op": "key.create", "user_id": "u-od", "organization_id": "o-a"},
                "成员关系已停用",
            ),
            (
                "team_membership_disabled",
                {"op": "key.create", "user_id": "u-a2", "team_id": "tm-a", "organization_id": "o-a"},
                "成员关系已停用",
            ),
            (
                "agent_disabled",
                {"op": "key.create", "agent_id": "a-off", "organization_id": "o-a"},
                "Agent 已停用或被隔离",
            ),
            (
                "agent_isolated",
                {"op": "key.create", "agent_id": "a-kill", "organization_id": "o-a"},
                "Agent 已停用或被隔离",
            ),
            (
                "org_disabled",
                {"op": "key.create", "user_id": "u-a", "organization_id": "o-off"},
                "组织已停用",
            ),
            (
                "cross_tenant",
                {"op": "key.create", "user_id": "u-t2", "organization_id": "o-a"},
                "租户不一致",
            ),
            (
                "old_db_missing_columns",
                {"op": "key.create", "user_id": "u-a", "organization_id": "o-a"},
                "身份库缺少新身份模型表或新归属列，先运行 admin migrate --keys",
            ),
        ]
        for name, op, error in cases:
            self.plans.clear()
            self.plan_errors = [error]
            calls_before = len(self.admin_calls)
            response = await self._plan([op])
            self.assertEqual(response.status_code, 200, f"{name}: {response.text}")
            body = response.json()
            self.assertFalse(body["report"]["ok"], name)
            self.assertEqual(body["exit_code"], 2, name)
            self.assertTrue(any(error in message for message in body["report"]["errors"]), f"{name}: {body}")
            self.assertIsNone(body.get("change_token"), f"{name}: 非法归属不签发确认令牌")
            self.assertEqual(len(self.plans), 0, f"{name}: 非法归属不写计划表")
            self.assertEqual(response.text.count(APPLY_SECRET), 0, name)
            self.assertEqual(len(self.admin_calls), calls_before + 1, name)
            self.assertTrue(self.admin_calls[-1]["plan"])
            self.assertEqual(sum(1 for call in self.admin_calls if not call["plan"]), 0, name)
            self.assertEqual(self._key_rows(), keys_before, f"{name}: 零落库")
            self.assertEqual(self._audit_rows(), audit_before, f"{name}: 无成功审计")

    async def test_ac3_preview_then_ownership_disabled_apply_rejected_zero_change_no_secret(self):
        self.ctx = self._ctx(self.root_id)
        cases = [
            ("user", {"op": "key.create", "user_id": "u-a", "organization_id": "o-a"}, "用户已停用，不能给它签发密钥：u-a"),
            ("team", {"op": "key.create", "team_id": "tm-a", "service_account": True}, "团队已停用，不能签发密钥：tm-a"),
            (
                "membership",
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a"},
                "用户 u-a 在团队 tm-a 的成员关系已停用，不能签发密钥",
            ),
            (
                "project",
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "o-a", "project_id": "p-a"},
                "项目已停用，不能签发密钥：p-a",
            ),
            ("agent", {"op": "key.create", "agent_id": "a-a", "organization_id": "o-a"}, "Agent 已停用或被隔离，不能签发密钥：a-a"),
            ("org", {"op": "key.create", "user_id": "u-a", "organization_id": "o-a"}, "组织已停用，不能签发密钥：o-a"),
        ]
        for name, op, reason in cases:
            self.plans.clear()
            self.plan_errors = []
            self.apply_errors = []
            self.admin_calls.clear()
            keys_before = self._key_rows()
            audit_before = self._audit_rows()
            planned = await self._plan([op])
            self.assertEqual(planned.status_code, 200, f"{name}: {planned.text}")
            self.assertTrue(planned.json()["report"]["ok"], name)
            token = planned.json()["change_token"]
            self.assertTrue(token, name)
            proof_resp = await self._proof(token)
            self.assertEqual(proof_resp.status_code, 200, f"{name}: {proof_resp.text}")
            self.apply_errors = [reason]
            applied = await self._apply(token, proof_resp.json()["reauth_token"])
            self.assertEqual(applied.status_code, 422, f"{name}: {applied.text}")
            body = applied.json()
            self.assertFalse(body["report"]["ok"], name)
            self.assertTrue(any(reason in message for message in body["report"]["errors"]), f"{name}: {body}")
            self.assertNotIn("secret", body, f"{name}: 被拒绝的应用不返回明文")
            self.assertEqual(applied.text.count(APPLY_SECRET), 0, name)
            self.assertEqual(self._key_rows(), keys_before, f"{name}: 整单拒绝零落库")
            self.assertEqual(self._audit_rows(), audit_before, f"{name}: 不写成功审计")
            apply_calls = [call for call in self.admin_calls if not call["plan"]]
            self.assertEqual(len(apply_calls), 1, f"{name}: 应用只调一次网关")
