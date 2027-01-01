"""议题 #246：吊销一把密钥，立即生效（管理面端到端与边界测试）。

对应 docs/test/246-单把密钥吊销.md（AC-1 至 AC-4）。
只改测试与测试夹具，不改产品运行代码；所有密钥材料都是明显的测试哨兵。

覆盖：
- AC-1 页面列表吊销：计划返回确认卡影响面（目标标识/主体/所属组织/近 30 天调用数或算不出来/立即生效与不可恢复与无需重载提示）、
  已吊销无按钮由前端测试守卫、预览零写库、取消零变化、二次验证后应用落库且不重载、审计可查、同明文失败与上游零请求由
  gateway/tests/key_lifecycle.rs 既有黑盒用例与本方案变异证据守卫；
- AC-2 详情页与对话线同源：对话 key_revoke 表单预填编号与脱敏前缀、页面与对话计划/影响面/二次验证/落库同源、状态一致；
- AC-3 已过期密钥可吊销且状态显示已吊销、重复吊销允许且无数据变化并照常记一条变更审计、不存在密钥预览拒绝零写库、
  同主体其他密钥与主体/组织不受影响；
- AC-4 组织管理员/团队管理员本范围成功、跨范围拒绝零变化、无密钥写权限角色拒绝零变化、缺/错二次验证零变化
  （既有 reauth_failed 认证事件按现状保留，不计入变更审计）、取消零变化、正确二次验证成功并记审计、证据脱敏。

测试用 GATEWAY_BIN 桩按网关 admin apply 子进程契约读写临时身份库与登记库审计，验证管理面链路；
真实网关的落库、立即失败关闭与审计行为由 gateway 的既有 Rust 用例守卫（见测试方案）。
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
from server.auth import bindings
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import routes as chat_routes
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!246"
WRONG_PASSWORD = "WrongPassw0rd!246"

# 明显测试哨兵：不是真实密钥，只用于证明响应与审计不回显密钥哈希或明文。
HASH_SENTINELS = (
    "HASH-FIXTURE-SENTINEL-246-ACTIVE",
    "HASH-FIXTURE-SENTINEL-246-NOPREFIX",
    "HASH-FIXTURE-SENTINEL-246-EXPIRED",
    "HASH-FIXTURE-SENTINEL-246-REVOKED-EXPIRED",
    "HASH-FIXTURE-SENTINEL-246-TEAM-A",
    "HASH-FIXTURE-SENTINEL-246-TEAM-B",
    "HASH-FIXTURE-SENTINEL-246-ORG-B",
)
PREFIX_ACTIVE = "agw-test246-active"
PREFIX_EXPIRED = "agw-test246-expired"
PREFIX_TEAM_A = "agw-test246-tma"

STUB_TEMPLATE = r'''#!/usr/bin/env python3
"""#246 测试桩：按网关 admin apply 子进程契约模拟 key.revoke 的计划/应用与审计。"""
import json
import sqlite3
import sys
from datetime import datetime, timezone

CONFIG_PATH = __CONFIG_PATH__
KEY_COLUMNS = (
    "key_prefix", "expires_at", "created_at", "note", "allowed_models", "blocked", "key_alias",
    "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def insert_audit(conn, row):
    conn.execute(
        "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason,"
        " ops_json, result, category, scope, detail, changes_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        row,
    )


def row_view(conn, key_id):
    cols = {row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()}
    wanted = ["id", "tenant_id", "enabled"] + [column for column in KEY_COLUMNS if column in cols]
    row = conn.execute(
        "SELECT " + ", ".join(wanted) + " FROM virtual_keys WHERE id = ?", (key_id,)
    ).fetchone()
    if row is None:
        return None
    data = dict(zip(wanted, row))
    data["enabled"] = bool(data["enabled"])
    return data


def build_plan(doc, keys_path):
    changes = []
    errors = []
    conn = sqlite3.connect(keys_path)
    conn.row_factory = sqlite3.Row
    try:
        for op in doc.get("ops") or []:
            name = op.get("op") if isinstance(op, dict) else ""
            if name == "key.revoke":
                key_id = str(op.get("id") or "")
                before = row_view(conn, key_id)
                if before is None:
                    errors.append("密钥不存在：" + key_id)
                    changes.append(
                        {"op": "key.revoke", "id": key_id, "before": None, "after": None}
                    )
                else:
                    after = dict(before)
                    after["enabled"] = False
                    changes.append(
                        {"op": "key.revoke", "id": key_id, "before": before, "after": after}
                    )
            else:
                errors.append("测试桩不支持的操作：" + str(name))
    finally:
        conn.close()
    report = {
        "ok": not errors,
        "mode": "plan",
        "change_id": doc.get("change_id"),
        "replayed": False,
        "exit_code": 0 if not errors else 2,
        "changes": changes,
        "errors": errors,
        "reload_required": False,
    }
    return report, 0 if not errors else 2


def main():
    config = json.loads(open(CONFIG_PATH, encoding="utf-8").read())
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    registry = argv[argv.index("--registry") + 1]
    keys = argv[argv.index("--keys") + 1]
    doc = json.load(sys.stdin)
    with open(config["calls"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    report, code = build_plan(doc, keys)
    change_id = doc.get("change_id") or "c_unknown"
    conn = sqlite3.connect(registry)
    try:
        if plan_only:
            sys.stdout.write(json.dumps(report, ensure_ascii=False))
            return code
        if not report["ok"]:
            insert_audit(
                conn,
                (
                    change_id, "hash-" + change_id, now_iso(), doc.get("actor") or "admin",
                    doc.get("source_ip") or "", doc.get("reason") or "",
                    json.dumps(doc.get("ops") or [], ensure_ascii=False), "rejected", "key",
                    None, "", "[]",
                ),
            )
            conn.commit()
            report["mode"] = "apply"
            sys.stdout.write(json.dumps(report, ensure_ascii=False))
            return code
        diffs = []
        kconn = sqlite3.connect(keys)
        try:
            for change in report["changes"]:
                before = change.get("before") or {}
                after = change.get("after") or {}
                diff = {}
                if before.get("enabled") != after.get("enabled"):
                    diff["enabled"] = [before.get("enabled"), after.get("enabled")]
                diffs.append({"op": change["op"], "id": change["id"], "diff": diff})
                kconn.execute(
                    "UPDATE virtual_keys SET enabled = 0 WHERE id = ?", (change["id"],)
                )
            kconn.commit()
        finally:
            kconn.close()
        affected = doc.get("affected_orgs")
        scope = ",".join(str(org) for org in affected) if isinstance(affected, list) else None
        insert_audit(
            conn,
            (
                change_id, "hash-" + change_id, now_iso(), doc.get("actor") or "admin",
                doc.get("source_ip") or "", doc.get("reason") or "",
                json.dumps(doc.get("ops") or [], ensure_ascii=False), "applied", "key",
                scope, "", json.dumps(diffs, ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    report["mode"] = "apply"
    report["replayed"] = False
    sys.stdout.write(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


class SingleKeyRevokeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.config_path = root / "gateway-config.json"
        self.calls_path = root / "gateway-calls.jsonl"
        self.stub_path = root / "fake_gateway.py"

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        self.root_id, self._root_login = self._make_account("root246", "internal", "platform_admin")
        self.orgadmin_id, _ = self._make_account("orgadmin246", "external", None)
        self.teamlead_id, _ = self._make_account("teamlead246", "external", None)
        no_write = {}
        for login, role in (
            ("ops246", "ops"),
            ("cost246", "cost_admin"),
            ("readonly246", "internal_readonly"),
            ("member246", "internal_member"),
        ):
            account_id, _ = self._make_account(login, "internal", role)
            no_write[role] = account_id
        self.no_write_ids = no_write

        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        yesterday = (now - timedelta(days=1)).date().isoformat()
        past = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        created = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.past = past

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                priority INTEGER, enabled INTEGER
            );
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT,
                source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT,
                scope TEXT, detail TEXT, changes_json TEXT
            );
            INSERT INTO settings VALUES ('usage.day_offset', '0');
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            f"""
            CREATE TABLE organizations (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
                enabled INTEGER NOT NULL, name TEXT
            );
            CREATE TABLE users (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
                login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
            );
            CREATE TABLE organization_memberships (
                user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE teams (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
                name TEXT, team_alias TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE team_memberships (
                team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
            );
            CREATE TABLE projects (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT,
                project_alias TEXT, name TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
            );
            CREATE TABLE agents (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT,
                enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
                default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT,
                note TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0,
                key_alias TEXT, user_id TEXT, organization_id TEXT, team_id TEXT,
                project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0,
                metadata TEXT
            );
            INSERT INTO organizations VALUES ('org-a', 't1', 'internal', 1, '研发部');
            INSERT INTO organizations VALUES ('org-b', 't1', 'external', 1, '外部组织');
            INSERT INTO users VALUES ('sub-1', 't1', 'internal', 'alice', 'Alice', 'Alice', 1, 'active');
            INSERT INTO users VALUES ('sub-2', 't1', 'internal', 'bob', 'Bob', 'Bob', 1, 'active');
            INSERT INTO organization_memberships VALUES ('sub-1', 'org-a', 'org_member', 1);
            INSERT INTO organization_memberships VALUES ('sub-2', 'org-a', 'org_member', 1);
            INSERT INTO organization_memberships VALUES ('sub-2', 'org-b', 'org_member', 1);
            INSERT INTO organization_memberships VALUES ('{self.orgadmin_id}', 'org-a', 'org_admin', 1);
            INSERT INTO organization_memberships VALUES ('{self.teamlead_id}', 'org-a', 'org_member', 1);
            INSERT INTO teams VALUES ('tm-a', 't1', 'org-a', '团队 A', 'team-a', '', NULL, 1);
            INSERT INTO teams VALUES ('tm-b', 't1', 'org-b', '团队 B', 'team-b', '', NULL, 1);
            INSERT INTO team_memberships VALUES ('tm-a', '{self.teamlead_id}', 'admin', 1);
            INSERT INTO team_memberships VALUES ('tm-b', 'sub-2', 'user', 1);
            INSERT INTO projects VALUES ('p-a', 't1', 'tm-a', 'proj-a', '项目 A', '', NULL, 1);
            INSERT INTO projects VALUES ('p-b', 't1', 'tm-b', 'proj-b', '项目 B', '', NULL, 1);
            INSERT INTO agents VALUES ('agent-1', 't1', 'Agent 1', 1, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-active', 't1', '{HASH_SENTINELS[0]}', 1, NULL, '{PREFIX_ACTIVE}',
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-noprefix', 't1', '{HASH_SENTINELS[1]}', 1, NULL, NULL,
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-expired', 't1', '{HASH_SENTINELS[2]}', 1, '{past}', '{PREFIX_EXPIRED}',
                '{created}', '', NULL, 0, '', 'sub-2', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-revoked-expired', 't1', '{HASH_SENTINELS[3]}', 0, '{past}', 'agw-test246-revexp',
                '{created}', '', NULL, 0, '', 'sub-2', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-team-a', 't1', '{HASH_SENTINELS[4]}', 1, NULL, '{PREFIX_TEAM_A}',
                '{created}', '', NULL, 0, '', NULL, 'org-a', 'tm-a', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-team-b', 't1', '{HASH_SENTINELS[5]}', 1, NULL, 'agw-test246-tmb',
                '{created}', '', NULL, 0, '', NULL, 'org-b', 'tm-b', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-org-b', 't1', '{HASH_SENTINELS[6]}', 1, NULL, 'agw-test246-orgb',
                '{created}', '', NULL, 0, '', 'sub-2', 'org-b', 'tm-b', 'p-b', NULL, 0);
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT
            );
            """
        )
        conn.executemany(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    today, "org-a", "internal", "", "", "k-active", "m-alpha", "deepseek",
                    "e1", 200, 4, 0, 0, 40, 20, 0, 0, f"{today}T08:00:00Z",
                ),
                (
                    yesterday, "org-a", "internal", "", "", "k-active", "m-alpha", "deepseek",
                    "e1", 200, 2, 0, 0, 20, 10, 0, 0, f"{yesterday}T08:00:00Z",
                ),
            ],
        )
        conn.commit()
        conn.close()

        self.config_path.write_text(
            json.dumps({"calls": str(self.calls_path)}), encoding="utf-8"
        )
        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.config_path))),
            encoding="utf-8",
        )
        self.stub_path.chmod(0o755)

        self.session_ctx = self._ctx(self.root_id, "root246", "internal")
        self.gateway_reload = mock.AsyncMock()
        self.record_reload = mock.AsyncMock()
        self.plans: dict = {}
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BIN", str(self.stub_path)),
            mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30),
            mock.patch.object(main, "_session", side_effect=lambda request: self.session_ctx),
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", self.plans),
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

    # ── 夹具助手 ────────────────────────────────────────────────────────────

    def _make_account(self, login: str, kind: str, role: str | None) -> tuple[str, str]:
        account, invite = self.store.create_account(
            login, kind, login.title(), created_by="bootstrap"
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"], login

    def _role_of(self, account_id: str | None) -> str | None:
        if not account_id:
            return None
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
            return stored
        derived = bindings.derived_org_role(main, account_id)
        return derived if derived is not None else stored

    @staticmethod
    def _ctx(account_id: str, login: str, kind: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login,
            "display_name": login,
            "kind": kind,
            "session_id": "sess-246-" + login,
        }

    def _as_root(self) -> None:
        self.session_ctx = self._ctx(self.root_id, "root246", "internal")

    def _as(self, account_id: str, login: str, kind: str) -> None:
        self.session_ctx = self._ctx(account_id, login, kind)

    def _calls(self) -> list[dict]:
        if not self.calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _plan_calls(self) -> list[dict]:
        return [call for call in self._calls() if call["plan"]]

    def _apply_calls(self) -> list[dict]:
        return [call for call in self._calls() if not call["plan"]]

    def _keys_snapshot(self) -> list[tuple]:
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute(
                "SELECT id, tenant_id, key_hash, enabled, default_project_id, default_application_id,"
                " default_tool_id, expires_at, key_prefix, created_at, note, allowed_models,"
                " blocked, key_alias, user_id, organization_id, team_id, project_id, agent_id,"
                " is_service_account, metadata FROM virtual_keys ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def _key_row(self, key_id: str) -> tuple:
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute(
                "SELECT id, enabled, key_prefix, expires_at, user_id, organization_id, team_id,"
                " project_id, agent_id, is_service_account, note, key_alias FROM virtual_keys"
                " WHERE id = ?",
                (key_id,),
            ).fetchone()
        finally:
            conn.close()

    def _subjects_and_orgs_snapshot(self) -> tuple:
        conn = sqlite3.connect(self.keys)
        try:
            users = conn.execute(
                "SELECT id, enabled, status FROM users WHERE id IN ('sub-1', 'sub-2') ORDER BY id"
            ).fetchall()
            orgs = conn.execute(
                "SELECT id, enabled, name FROM organizations ORDER BY id"
            ).fetchall()
            return users, orgs
        finally:
            conn.close()

    def _audit_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT change_id, ts, actor, source_ip, reason, ops_json, result, category,"
                    " scope, detail, changes_json FROM admin_changes ORDER BY rowid"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _audit_text(self) -> str:
        return json.dumps(self._audit_rows(), ensure_ascii=False)

    def _assert_redacted(self, text: str, label: str = "响应") -> None:
        for sentinel in HASH_SENTINELS:
            self.assertNotIn(sentinel, text, f"{label}不得包含密钥哈希哨兵")
        self.assertNotIn("key_hash", text, f"{label}不得包含 key_hash 字段")
        self.assertNotIn(PASSWORD, text, f"{label}不得包含口令")
        self.assertNotIn(WRONG_PASSWORD, text, f"{label}不得包含错误口令")

    async def _plan(self, key_id: str, *, form: dict | None = None, reason: str = "吊销测试密钥") -> httpx.Response:
        body: dict = {"ops": [{"op": "key.revoke", "id": key_id}], "reason": reason}
        if form is not None:
            body["form"] = form
        return await self.client.post("/api/change/plan", json=body)

    async def _apply(self, token: str, *, proof: str | None = None) -> httpx.Response:
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers=headers
        )

    async def _reauth(self, change_token: str, password: str = PASSWORD) -> httpx.Response:
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": password}
        )

    async def _apply_with_password(self, token: str) -> httpx.Response:
        reauthed = await self._reauth(token)
        self.assertEqual(reauthed.status_code, 200, reauthed.text)
        proof = reauthed.json()["reauth_token"]
        return await self._apply(token, proof=proof)

    async def _assert_zero_change(
        self,
        *,
        keys_before: list[tuple],
        audit_before: int,
        apply_calls_before: int,
        label: str,
    ) -> None:
        self.assertEqual(self._keys_snapshot(), keys_before, f"{label}：密钥库不得变化")
        self.assertEqual(len(self._audit_rows()), audit_before, f"{label}：变更审计不得新增")
        self.assertEqual(len(self._apply_calls()), apply_calls_before, f"{label}：不得触发落库")

    # ── AC-1：页面列表吊销与确认卡影响面 ────────────────────────────────────

    async def test_ac1_plan_confirm_card_impact_target_org_calls_and_prompts(self) -> None:
        keys_before = self._keys_snapshot()
        self.assertEqual(self._audit_rows(), [])

        planned = await self._plan("k-active")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "计划响应")
        body = planned.json()
        self.assertTrue(body["report"]["ok"])
        self.assertIs(body["report"]["reload_required"], False)
        change = body["report"]["changes"][0]
        self.assertEqual(change["op"], "key.revoke")
        self.assertEqual(change["id"], "k-active")
        self.assertIs(change["before"]["enabled"], True)
        self.assertIs(change["after"]["enabled"], False)
        self.assertEqual(change["after"], {**change["before"], "enabled": False})

        impact = body["impact"]
        self.assertTrue(impact["available"])
        self.assertEqual(impact["window_days"], 30)
        self.assertEqual(
            impact["key_ops"],
            [
                {
                    "op": "key.revoke",
                    "id": "k-active",
                    "subject_id": "sub-1",
                    "enabled_before": True,
                    "key_prefix": PREFIX_ACTIVE,
                }
            ],
        )
        self.assertEqual(impact["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(impact["calls"], 6, "近 30 天调用数取用量日汇总")
        self.assertEqual(impact["keys"], 1)

        confirm = body["confirm"]
        self.assertTrue(confirm["confirmable"], confirm)
        self.assertEqual(confirm["missing"], [])
        self.assertIn("key.revoke", confirm["what"])
        self.assertIn("k-active", confirm["what"])
        self.assertIn("不涉及（这份变更动的是身份库", confirm["model_groups"])
        self.assertEqual(confirm["reload"], "不需要重载")

        self.assertIs(body["reauth"]["required"], True)
        self.assertEqual(body["reauth"]["ops"], ["key.revoke"])
        token = body["change_token"]
        self.assertTrue(token)
        self.assertIn(token, self.plans)

        plan_calls = self._plan_calls()
        self.assertEqual(len(plan_calls), 1)
        argv = plan_calls[0]["argv"]
        self.assertIn("--plan", argv)
        self.assertIn("--keys", argv)
        self.assertIn(str(self.keys), argv)
        doc = plan_calls[0]["doc"]
        self.assertEqual(doc["actor"], self.root_id)
        self.assertEqual(doc["ops"], [{"op": "key.revoke", "id": "k-active"}])
        self.assertEqual(doc["reason"], "吊销测试密钥")
        # 预览调用发生在估算影响面之前；应用调用时文档已带受影响组织。
        self.assertNotIn("affected_orgs", doc)

        # 预览与取消（不调用 apply）都零变化：密钥仍启用、无审计、无落库调用。
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="取消/预览",
        )
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-active"]["status"], "active")

    async def test_ac1_no_prefix_shows_id_and_usage_unavailable_reports_null_not_zero(self) -> None:
        planned = await self._plan("k-noprefix")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"])
        op_impact = body["impact"]["key_ops"][0]
        self.assertEqual(op_impact["id"], "k-noprefix")
        self.assertIsNone(op_impact["key_prefix"], "无前缀密钥回退用编号展示")
        self.assertEqual(op_impact["subject_id"], "sub-1")
        self.assertEqual(body["impact"]["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(body["impact"]["calls"], 0, "用量库可用且无调用时真实的 0")
        self.assertTrue(body["change_token"])

        # 用量库没接：calls 为 null（明确提示算不出来），不是 0，也不阻断确认与令牌签发。
        with mock.patch.object(main, "USAGE_DB", ""):
            missing = await self._plan("k-active")
        self.assertEqual(missing.status_code, 200, missing.text)
        missing_body = missing.json()
        self.assertTrue(missing_body["impact"]["available"])
        self.assertIsNone(missing_body["impact"]["calls"], "算不出来必须是 null，不能误报 0")
        self.assertTrue(missing_body["confirm"]["confirmable"])
        self.assertTrue(missing_body["change_token"])

        # 用量库读不了（缺汇总表）：同样返回 null，不 500。
        broken = Path(self.tmp.name) / "usage-broken.db"
        sqlite3.connect(broken).close()
        with mock.patch.object(main, "USAGE_DB", str(broken)):
            unreadable = await self._plan("k-active")
        self.assertEqual(unreadable.status_code, 200, unreadable.text)
        self.assertTrue(unreadable.json()["impact"]["available"])
        self.assertIsNone(unreadable.json()["impact"]["calls"])
        self.assertTrue(unreadable.json()["change_token"])

    async def test_ac1_apply_revokes_immediately_with_audit_and_list_detail_consistency(self) -> None:
        planned = await self._plan("k-active")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        token = body["change_token"]

        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self._assert_redacted(applied.text, "应用响应")
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["reload"], {"called": False, "ok": None, "detail": None})
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

        apply_calls = self._apply_calls()
        self.assertEqual(len(apply_calls), 1)
        self.assertIn("--keys", apply_calls[0]["argv"])
        self.assertFalse(apply_calls[0]["plan"])
        self.assertEqual(apply_calls[0]["doc"]["actor"], self.root_id)
        self.assertEqual(apply_calls[0]["doc"]["reason"], "吊销测试密钥")
        self.assertEqual(apply_calls[0]["doc"]["affected_orgs"], ["org-a"])

        row = self._key_row("k-active")
        self.assertEqual(row[0], "k-active")
        self.assertEqual(row[1], 0, "吊销只把启用标志置 0")
        self.assertEqual(row[2], PREFIX_ACTIVE)
        self.assertEqual(row[4:7], ("sub-1", "org-a", None))

        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self._assert_redacted(self._audit_text(), "审计记录")
        entry = audit[0]
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["category"], "key")
        self.assertEqual(entry["scope"], "org-a")
        self.assertEqual(entry["reason"], "吊销测试密钥")
        self.assertEqual(json.loads(entry["ops_json"]), [{"op": "key.revoke", "id": "k-active"}])
        self.assertEqual(
            json.loads(entry["changes_json"]),
            [{"op": "key.revoke", "id": "k-active", "diff": {"enabled": [True, False]}}],
        )

        changes = await self.client.get("/api/changes", params={"category": "key"})
        self.assertEqual(changes.status_code, 200, changes.text)
        self._assert_redacted(changes.text, "变更记录接口")
        records = [row for row in changes.json()["changes"] if row["change_id"] == entry["change_id"]]
        self.assertEqual(len(records), 1, "审计可查且可按分类检索")
        self.assertEqual(records[0]["result"], "applied")
        self.assertEqual(records[0]["changes"][0]["diff"], {"enabled": [True, False]})

        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        self._assert_redacted(listed.text, "密钥列表")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-active"]["status"], "revoked")
        self.assertIs(rows["k-active"]["enabled"], False)
        self.assertEqual(rows["k-active"]["key_prefix"], PREFIX_ACTIVE)

        detail = await self.client.get("/api/keys/k-active")
        self.assertEqual(detail.status_code, 200, detail.text)
        self._assert_redacted(detail.text, "密钥详情")
        self.assertEqual(detail.json()["key"]["status"], "revoked")
        self.assertEqual(detail.json()["key"]["status"], rows["k-active"]["status"], "列表与详情状态一致")

    # ── AC-2：详情页与对话线同源 ────────────────────────────────────────────

    async def test_ac2_detail_and_chat_same_plan_impact_reauth_and_state(self) -> None:
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_revoke"], "key.write")
        self.assertEqual(chat_write.WRITE_KINDS["key_revoke"]["op"], "key.revoke")

        proposed = chat_write.propose("key_revoke", {"id": "k-active"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "key.revoke")
        self.assertEqual(proposed["prefill"]["id"], "k-active")
        self.assertEqual(proposed["prefill"]["key_prefix"], PREFIX_ACTIVE)
        self._assert_redacted(json.dumps(proposed, ensure_ascii=False), "对话表单预填")
        form = proposed["form"]
        self.assertEqual(form["action"], "plan_key_revoke")
        fields = {field["name"]: field for field in form["fields"]}
        self.assertTrue(fields["id"].get("required"))
        self.assertEqual(fields["id"]["value"], "k-active")
        self.assertEqual(fields["key_prefix"]["value"], PREFIX_ACTIVE, "预填脱敏前缀供展示")
        self.assertIn("吊销", form["title"])

        via_tool = chat_routes.run_tool(
            "propose_key_revoke", {"id": "k-active"}, role="platform_admin"
        )
        self.assertTrue(via_tool["ok"], via_tool)
        self.assertEqual(via_tool["prefill"]["key_prefix"], PREFIX_ACTIVE)
        self._assert_redacted(json.dumps(via_tool, ensure_ascii=False), "对话工具结果")

        missing_prefill = chat_write.propose("key_revoke", {"id": "k-missing"})
        self.assertFalse(missing_prefill["ok"])
        self.assertIn("没有这把密钥", missing_prefill["error"])
        no_id = chat_write.propose("key_revoke", {})
        self.assertFalse(no_id["ok"])
        self.assertIn("要给密钥编号", no_id["error"])

        # 页面线（列表/详情同一操作形状）与对话线（带表单声明）计划同源。
        page_plan = await self._plan("k-active")
        self.assertEqual(page_plan.status_code, 200, page_plan.text)
        chat_form = {
            "kind": "key_revoke",
            "values": {"id": "k-active", "key_prefix": PREFIX_ACTIVE},
        }
        chat_plan = await self._plan("k-active", form=chat_form, reason="对话吊销测试密钥")
        self.assertEqual(chat_plan.status_code, 200, chat_plan.text)
        page_body = page_plan.json()
        chat_body = chat_plan.json()
        for field in ("changes", "errors", "ok", "reload_required"):
            self.assertEqual(page_body["report"][field], chat_body["report"][field], field)
        self.assertEqual(page_body["impact"], chat_body["impact"])
        self.assertEqual(page_body["confirm"], chat_body["confirm"])
        self.assertEqual(page_body["reauth"], chat_body["reauth"])
        self.assertTrue(page_body["change_token"])
        self.assertTrue(chat_body["change_token"])

        # 对话线确认卡影响面：主体、所属组织、近 30 天调用数与提示文案同源（前端断言文案，后端给全字段）。
        chat_impact = chat_body["impact"]
        self.assertEqual(chat_impact["key_ops"][0]["subject_id"], "sub-1")
        self.assertEqual(chat_impact["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(chat_impact["calls"], 6)
        self.assertEqual(chat_body["confirm"]["reload"], "不需要重载")
        self.assertTrue(chat_body["reauth"]["required"])

        applied = await self._apply_with_password(chat_body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(applied.json()["reload"]["called"], False)
        self.assertEqual(len(self._audit_rows()), 1)

        detail = await self.client.get("/api/keys/k-active")
        listed = await self.client.get("/api/keys")
        self.assertEqual(detail.json()["key"]["status"], "revoked")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-active"]["status"], "revoked", "对话吊销后页面列表与详情一致")

    # ── AC-3：过期吊销、重复吊销、不存在拒绝、其他密钥不受影响 ──────────────

    async def test_ac3_expired_key_revoke_shows_revoked_and_other_keys_unaffected(self) -> None:
        before = await self.client.get("/api/keys/k-expired")
        self.assertEqual(before.status_code, 200, before.text)
        self.assertEqual(before.json()["key"]["status"], "expired", "动态过去到期时间推导为已过期")
        self.assertIs(before.json()["key"]["enabled"], True)

        already_revoked = await self.client.get("/api/keys/k-revoked-expired")
        self.assertEqual(already_revoked.status_code, 200, already_revoked.text)
        self.assertEqual(
            already_revoked.json()["key"]["status"], "revoked", "已吊销且已过期时吊销优先"
        )

        others_before = self._subjects_and_orgs_snapshot()
        keys_before_other = {kid: self._key_row(kid) for kid in ("k-active", "k-noprefix", "k-org-b")}

        planned = await self._plan("k-expired")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertIs(body["report"]["reload_required"], False)
        self.assertEqual(body["impact"]["key_ops"][0]["subject_id"], "sub-2")
        self.assertEqual(body["impact"]["organizations"], [{"org_id": "org-a"}])
        self.assertTrue(body["change_token"])

        applied = await self._apply_with_password(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(len(self._audit_rows()), 1)

        after_list = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in after_list.json()["keys"]}
        self.assertEqual(rows["k-expired"]["status"], "revoked", "过期密钥吊销后状态显示已吊销")
        detail = await self.client.get("/api/keys/k-expired")
        self.assertEqual(detail.json()["key"]["status"], "revoked")
        self.assertEqual(rows["k-revoked-expired"]["status"], "revoked")

        # 同主体其他密钥、其他密钥与主体/组织状态不受影响。
        for kid, expected in keys_before_other.items():
            self.assertEqual(self._key_row(kid), expected, f"吊销 k-expired 不得改动 {kid}")
        self.assertEqual(rows["k-active"]["status"], "active")
        self.assertEqual(rows["k-noprefix"]["status"], "active")
        self.assertEqual(rows["k-org-b"]["status"], "active")
        self.assertEqual(self._subjects_and_orgs_snapshot(), others_before)

    async def test_ac3_repeat_revoke_allowed_no_data_change_one_new_audit_row_each(self) -> None:
        first_plan = await self._plan("k-active", reason="首次吊销")
        first_applied = await self._apply_with_password(first_plan.json()["change_token"])
        self.assertEqual(first_applied.status_code, 200, first_applied.text)
        self.assertEqual(len(self._audit_rows()), 1)
        row_after_first = self._key_row("k-active")
        self.assertEqual(row_after_first[1], 0)

        second_plan = await self._plan("k-active", reason="重复吊销")
        self.assertEqual(second_plan.status_code, 200, second_plan.text)
        body = second_plan.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertIs(body["report"]["reload_required"], False)
        change = body["report"]["changes"][0]
        self.assertIs(change["before"]["enabled"], False)
        self.assertIs(change["after"]["enabled"], False)
        self.assertEqual(body["impact"]["key_ops"][0]["enabled_before"], False)
        self.assertTrue(body["confirm"]["confirmable"])
        self.assertIs(body["reauth"]["required"], True)
        token = body["change_token"]
        self.assertTrue(token)

        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertIs(applied.json()["report"]["reload_required"], False)

        self.assertEqual(self._key_row("k-active"), row_after_first, "重复吊销不产生数据变化")
        audit = self._audit_rows()
        self.assertEqual(len(audit), 2, "每次重复吊销照常记录一条变更审计")
        second_audit = audit[1]
        self.assertEqual(second_audit["result"], "applied")
        self.assertEqual(second_audit["category"], "key")
        self.assertEqual(second_audit["reason"], "重复吊销")
        self.assertEqual(
            json.loads(second_audit["changes_json"]),
            [{"op": "key.revoke", "id": "k-active", "diff": {}}],
            "重复吊销的审计差异为空",
        )
        self._assert_redacted(self._audit_text(), "重复吊销审计")

        changes = await self.client.get("/api/changes", params={"category": "key"})
        key_rows = [r for r in changes.json()["changes"] if r["category"] == "key"]
        self.assertEqual(len(key_rows), 2)

    async def test_ac3_nonexistent_key_preview_rejected_without_write_or_plan_token(self) -> None:
        keys_before = self._keys_snapshot()
        planned = await self._plan("k-missing")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertFalse(body["report"]["ok"], "不存在的密钥预览被拒")
        self.assertTrue(
            any("密钥不存在：k-missing" in error for error in body["report"]["errors"]),
            body["report"],
        )
        self.assertEqual(body["report"]["changes"][0]["before"], None)
        self.assertEqual(body["report"]["changes"][0]["after"], None)
        self.assertIsNone(body["change_token"], "被拒计划不得签发 change_token")
        self.assertEqual(self.plans, {}, "被拒计划不得写入内存计划表")
        self.assertEqual(len(self._plan_calls()), 1)
        self.assertEqual(len(self._apply_calls()), 0)

        forged = await self._apply("forged-token-246")
        self.assertEqual(forged.status_code, 422)
        self.assertEqual(forged.json()["error"], "change_token_invalid")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="不存在密钥预览与伪造应用",
        )

    # ── AC-4：绑定范围、权限、二次验证与取消 ────────────────────────────────

    async def test_ac4_org_admin_scope_success_cross_scope_rejected_zero_change(self) -> None:
        self._as(self.orgadmin_id, "orgadmin246", "external")
        allowed = await self._plan("k-active", reason="组织管理员本范围吊销")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        body = allowed.json()
        self.assertTrue(body["change_token"], body["report"])
        applied = await self._apply_with_password(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(self._key_row("k-active")[1], 0)
        self.assertEqual(len(self._audit_rows()), 1)
        self.assertEqual(self._audit_rows()[0]["actor"], self.orgadmin_id)

        keys_before = self._keys_snapshot()
        cross = await self._plan("k-org-b", reason="组织管理员跨组织吊销")
        self.assertEqual(cross.status_code, 403, cross.text)
        cross_body = cross.json()
        self.assertEqual(cross_body["error"], "forbidden")
        self.assertEqual(cross_body["reason"], "out_of_scope")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=1,
            apply_calls_before=1,
            label="组织管理员跨组织吊销",
        )

        # 平台超管先预览另一组织的密钥；切换为组织管理员后直接应用这份计划也被拒且零变化。
        self._as_root()
        foreign = await self._plan("k-org-b", reason="跨范围计划")
        self.assertEqual(foreign.status_code, 200, foreign.text)
        foreign_token = foreign.json()["change_token"]
        self.assertTrue(foreign_token)
        self._as(self.orgadmin_id, "orgadmin246", "external")
        stolen_apply = await self._apply(foreign_token)
        self.assertEqual(stolen_apply.status_code, 403, stolen_apply.text)
        self.assertEqual(stolen_apply.json()["error"], "forbidden")
        self.assertEqual(stolen_apply.json()["reason"], "out_of_scope")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=1,
            apply_calls_before=1,
            label="组织管理员越权应用",
        )

    async def test_ac4_team_admin_scope_success_cross_scope_rejected_zero_change(self) -> None:
        self._as(self.teamlead_id, "teamlead246", "external")
        allowed = await self._plan("k-team-a", reason="团队管理员本团队吊销")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        body = allowed.json()
        self.assertTrue(body["change_token"], body["report"])
        applied = await self._apply_with_password(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-team-a")[1], 0)
        self.assertEqual(len(self._audit_rows()), 1)

        keys_before = self._keys_snapshot()
        for key_id, label in (("k-team-b", "跨团队"), ("k-active", "同组织非本团队个人密钥")):
            with self.subTest(key_id=key_id):
                denied = await self._plan(key_id, reason=label)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["error"], "forbidden")
                self.assertEqual(denied.json()["reason"], "out_of_scope")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=1,
            apply_calls_before=1,
            label="团队管理员跨范围吊销",
        )

    async def test_ac4_no_key_write_roles_rejected_zero_change(self) -> None:
        keys_before = self._keys_snapshot()
        for role, account_id in self.no_write_ids.items():
            with self.subTest(role=role):
                self._as(account_id, account_id, "internal")
                planned = await self._plan("k-active", reason=f"{role} 直接提交吊销")
                self.assertEqual(planned.status_code, 403, planned.text)
                body = planned.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "key.write")
                denied_tool = chat_routes.run_tool(
                    "propose_key_revoke", {"id": "k-active"}, role=role
                )
                self.assertFalse(denied_tool["ok"], denied_tool)
                self.assertIn("权限", denied_tool["error"])
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="无密钥写权限角色",
        )

        # 有权限账号预览后，无权限账号拿同一令牌直接应用也被拒且零变化。
        self._as_root()
        planned = await self._plan("k-active", reason="跨账号令牌测试")
        token = planned.json()["change_token"]
        self.assertTrue(token)
        self._as(self.no_write_ids["internal_readonly"], "readonly246", "internal")
        denied_apply = await self._apply(token)
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(denied_apply.json()["error"], "forbidden")
        self.assertEqual(denied_apply.json()["action"], "key.write")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="无权限账号直接应用",
        )

    async def test_ac4_reauth_missing_wrong_correct_and_cancel_leave_zero_change(self) -> None:
        keys_before = self._keys_snapshot()
        planned = await self._plan("k-active", reason="二次验证与取消")
        self.assertEqual(planned.status_code, 200, planned.text)
        token = planned.json()["change_token"]
        self.assertTrue(token)
        self.assertEqual(planned.json()["reauth"]["ops"], ["key.revoke"])

        # 取消：不调用应用，零变化。
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="取消",
        )

        # 缺二次验证凭据：403，未进入落库，密钥数据与变更审计零变化。
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertIn("再次验证", missing.json()["message"])
        self.assertIn(token, self.plans, "未通过二次验证的计划不得被消耗")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="缺二次验证",
        )

        # 错误二次验证凭据：403，零变化。
        invalid = await self._apply(token, proof="bad-reauth-token-246")
        self.assertEqual(invalid.status_code, 403, invalid.text)
        self.assertEqual(invalid.json()["error"], "reauth_invalid")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="错二次验证凭据",
        )

        # 错误当前密码：401；既有 reauth_failed 认证事件按现状记录，不属于变更审计；数据零变化。
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self._assert_redacted(wrong.text, "错误二次验证响应")
        failed_events = self.store.list_auth_events(limit=20, event="reauth_failed")
        self.assertEqual(len(failed_events), 1, "错误密码按现状记一条 reauth_failed 认证事件")
        self.assertEqual(failed_events[0]["result"], "failed")
        self.assertEqual(self._audit_rows(), [], "认证事件不是变更审计")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="错误当前密码",
        )

        # 正确二次验证：换取一次性凭证并应用成功，记一条变更审计。
        reauthed = await self._reauth(token)
        self.assertEqual(reauthed.status_code, 200, reauthed.text)
        self._assert_redacted(reauthed.text, "二次验证响应")
        proof = reauthed.json()["reauth_token"]
        self.assertTrue(proof)
        success_events = self.store.list_auth_events(limit=20, event="reauth_success")
        self.assertEqual(len(success_events), 1)

        applied = await self._apply(token, proof=proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self._assert_redacted(applied.text, "应用响应")
        self.assertNotIn(proof, applied.text, "响应不得回显二次验证凭证")
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(self._key_row("k-active")[1], 0)
        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["result"], "applied")
        self.assertEqual(audit[0]["category"], "key")
        self.assertEqual(audit[0]["reason"], "二次验证与取消")
        self._assert_redacted(self._audit_text(), "成功吊销审计")


if __name__ == "__main__":
    unittest.main()
