"""议题 #251：批量吊销密钥并受权限与二次验证约束（管理面接口层）。

对应 docs/test/251-批量吊销密钥.md（AC-1 至 AC-4）。
只改测试与测试夹具，不改产品运行代码；密钥哈希、前缀与口令全部是明显的测试哨兵。

覆盖：
- AC-1 批量多把 key.revoke 的计划影响面、确认投影、一次应用、审计一条 key 分类含各条改前改后、
  不重载与零泄露（已吊销/停用等过滤与文案由前端测试 batchKeyRevoke251.test.mjs 守卫）；
- AC-2 无 key.write 直接提交 403 零变化；组织管理员/团队管理员仅选范围内启用中密钥批量成功；
  混合集合含范围外密钥整单 403 out_of_scope、与不存在同文案不泄露存在性、零变化不部分吊销；
  平台超管全量正常；权限矩阵与二次验证机制不变；
- AC-3 超过 50 条 422 invalid_ops 零变化、恰好 50 条与 45 条放行；直接提交已吊销目标幂等成功、
  状态零变化、审计差异为空；含不存在目标与混合有效+不存在整单拒绝零写库零令牌；
  吊销不可逆（解封不能恢复启用中）；取消与缺/错/过期/一次性和跨计划二次验证均零变化；
- AC-4 页面批量与对话单把 key_revoke 同源（计划/影响面/确认/二次验证/应用/审计/免重载），
  对话只有单把工具与单字段表单、无批量工具或表单，chat.use 矩阵不变，越权与二次验证失败两线零变化。

真实网关的落库、立即失败关闭与上游零请求由 gateway 既有 Rust 用例
`key_lifecycle.rs::revoking_a_key_fails_closed_immediately_without_reload` 及其他既有守卫覆盖
（见测试方案「限制与映射」）；本文件用 GATEWAY_BIN 临时桩按网关 admin apply 子进程契约模拟。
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
from server.chat import tools as chat_tools
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!251"
WRONG_PASSWORD = "WrongPassw0rd!251"

HASH_SENTINELS = (
    "HASH-FIXTURE-SENTINEL-251-A1",
    "HASH-FIXTURE-SENTINEL-251-A2",
    "HASH-FIXTURE-SENTINEL-251-TA1",
    "HASH-FIXTURE-SENTINEL-251-TA2",
    "HASH-FIXTURE-SENTINEL-251-TA3",
    "HASH-FIXTURE-SENTINEL-251-REVOKED",
    "HASH-FIXTURE-SENTINEL-251-B1",
    "HASH-FIXTURE-SENTINEL-251-B2",
)
PREFIX_A1 = "agw-test251-a1"
PREFIX_A2 = "agw-test251-a2"
PREFIX_TEAM_1 = "agw-test251-ta1"
OUT_OF_SCOPE_MESSAGE = "只能操作所属组织或本团队的密钥。"

STUB_TEMPLATE = r'''#!/usr/bin/env python3
"""#251 测试桩：按网关 admin apply 子进程契约模拟多把 key.revoke / key.unblock 的计划、应用与审计。"""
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


def load_config():
    return json.loads(open(CONFIG_PATH, encoding="utf-8").read())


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
    if "blocked" in data:
        data["blocked"] = bool(data["blocked"])
    return data


def diff_of(before, after):
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {}
    diff = {}
    for field in ("enabled", "blocked"):
        if field in before or field in after:
            if before.get(field) != after.get(field):
                diff[field] = [before.get(field), after.get(field)]
    return diff


def build_plan(doc, keys_path):
    changes = []
    errors = []
    conn = sqlite3.connect(keys_path)
    conn.row_factory = sqlite3.Row
    try:
        for op in doc.get("ops") or []:
            name = op.get("op") if isinstance(op, dict) else ""
            if name not in ("key.revoke", "key.unblock"):
                errors.append("测试桩不支持的操作：" + str(name))
                continue
            key_id = str(op.get("id") or "")
            before = row_view(conn, key_id)
            if before is None:
                errors.append("密钥不存在：" + key_id)
                changes.append({"op": name, "id": key_id, "before": None, "after": None})
                continue
            after = dict(before)
            if name == "key.revoke":
                after["enabled"] = False
            else:
                after["blocked"] = False
            changes.append({"op": name, "id": key_id, "before": before, "after": after})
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
    cfg = load_config()
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    registry = argv[argv.index("--registry") + 1]
    keys = argv[argv.index("--keys") + 1]
    doc = json.load(sys.stdin)
    with open(cfg["calls"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    report, code = build_plan(doc, keys)
    change_id = doc.get("change_id") or "c_unknown"
    if not plan_only and change_id in (cfg.get("fail_apply") or []):
        # 模拟应用阶段失败（验证二次验证凭证一次性与零变化）；不改库、不写审计。
        report["mode"] = "apply"
        report["ok"] = False
        report["exit_code"] = 2
        report["errors"] = report.get("errors") or ["测试桩模拟应用失败"]
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 2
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
                diffs.append(
                    {"op": change["op"], "id": change["id"], "diff": diff_of(before, after)}
                )
                if change["op"] == "key.revoke":
                    kconn.execute("UPDATE virtual_keys SET enabled = 0 WHERE id = ?", (change["id"],))
                elif change["op"] == "key.unblock":
                    kconn.execute("UPDATE virtual_keys SET blocked = 0 WHERE id = ?", (change["id"],))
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


class BatchKeyRevoke251Tests(unittest.IsolatedAsyncioTestCase):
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
        self.root_id, self._root_login = self._make_account("root251", "internal", "platform_admin")
        self.orgadmin_id, _ = self._make_account("orgadmin251", "external", None)
        self.teamlead_id, _ = self._make_account("teamlead251", "external", None)
        no_write = {}
        for login, role in (
            ("ops251", "ops"),
            ("cost251", "cost_admin"),
            ("readonly251", "internal_readonly"),
            ("member251", "internal_member"),
        ):
            account_id, _ = self._make_account(login, "internal", role)
            no_write[role] = account_id
        self.no_write_ids = no_write

        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        created = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.created = created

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
                VALUES ('k-a-active-1', 't1', '{HASH_SENTINELS[0]}', 1, NULL, '{PREFIX_A1}',
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-a-active-2', 't1', '{HASH_SENTINELS[1]}', 1, NULL, '{PREFIX_A2}',
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-a-team-1', 't1', '{HASH_SENTINELS[2]}', 1, NULL, '{PREFIX_TEAM_1}',
                '{created}', '', NULL, 0, '', NULL, 'org-a', 'tm-a', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-a-team-2', 't1', '{HASH_SENTINELS[3]}', 1, NULL, 'agw-test251-ta2',
                '{created}', '', NULL, 0, '', NULL, 'org-a', 'tm-a', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-a-team-3', 't1', '{HASH_SENTINELS[4]}', 1, NULL, 'agw-test251-ta3',
                '{created}', '', NULL, 0, '', NULL, 'org-a', 'tm-a', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-a-revoked', 't1', '{HASH_SENTINELS[5]}', 0, NULL, 'agw-test251-rev',
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-b-active', 't1', '{HASH_SENTINELS[6]}', 1, NULL, 'agw-test251-b1',
                '{created}', '', NULL, 0, '', 'sub-2', 'org-b', 'tm-b', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-b-active-2', 't1', '{HASH_SENTINELS[7]}', 1, NULL, 'agw-test251-b2',
                '{created}', '', NULL, 0, '', 'sub-2', 'org-b', 'tm-b', NULL, NULL, 0);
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
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                today, "org-a", "internal", "", "", "k-a-active-1", "m-alpha", "deepseek",
                "e1", 200, 2, 0, 0, 20, 10, 0, 0, f"{today}T08:00:00Z",
            ),
        )
        conn.commit()
        conn.close()

        self._set_fail_apply([])
        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.config_path))),
            encoding="utf-8",
        )
        self.stub_path.chmod(0o755)

        self.session_ctx = self._ctx(self.root_id, "root251", "internal")
        self.gateway_reload = mock.AsyncMock()
        self.record_reload = mock.AsyncMock()
        self.plans: dict = {}
        self.used_tokens: dict = {}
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
            mock.patch.object(main, "_used_tokens", self.used_tokens),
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

    def _set_fail_apply(self, change_ids: list[str]) -> None:
        self.config_path.write_text(
            json.dumps({"calls": str(self.calls_path), "fail_apply": change_ids}),
            encoding="utf-8",
        )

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
            "session_id": "sess-251-" + login,
        }

    def _as_root(self) -> None:
        self.session_ctx = self._ctx(self.root_id, "root251", "internal")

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
                " project_id, agent_id, blocked FROM virtual_keys WHERE id = ?",
                (key_id,),
            ).fetchone()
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

    async def _plan_ops(
        self,
        ops: list[dict],
        *,
        form: dict | None = None,
        reason: str = "批量吊销测试",
    ) -> httpx.Response:
        body: dict = {"ops": ops, "reason": reason}
        if form is not None:
            body["form"] = form
        return await self.client.post("/api/change/plan", json=body)

    async def _plan(self, *key_ids: str, **kwargs) -> httpx.Response:
        return await self._plan_ops(
            [{"op": "key.revoke", "id": key_id} for key_id in key_ids], **kwargs
        )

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

    # ── AC-1：批量多把吊销的计划影响面、确认与应用 ──────────────────────────

    async def test_ac1_multi_key_plan_impact_apply_single_key_audit_and_redaction(self) -> None:
        keys_before = self._keys_snapshot()
        planned = await self._plan("k-a-active-1", "k-a-active-2", reason="页面批量吊销")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "批量计划响应")
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertIs(body["report"]["reload_required"], False)
        self.assertEqual(
            [change["id"] for change in body["report"]["changes"]],
            ["k-a-active-1", "k-a-active-2"],
        )
        for change in body["report"]["changes"]:
            self.assertEqual(change["op"], "key.revoke")
            self.assertIs(change["before"]["enabled"], True)
            self.assertIs(change["after"]["enabled"], False)
        self.assertEqual(
            [
                (item["id"], item["subject_id"], item["enabled_before"], item["key_prefix"])
                for item in body["impact"]["key_ops"]
            ],
            [
                ("k-a-active-1", "sub-1", True, PREFIX_A1),
                ("k-a-active-2", "sub-1", True, PREFIX_A2),
            ],
        )
        self.assertEqual(body["impact"]["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(body["impact"]["keys"], 2)
        self.assertEqual(body["impact"]["calls"], 2)
        self.assertIn("2 条——key.revoke k-a-active-1；key.revoke k-a-active-2", body["confirm"]["what"])
        self.assertIn("不涉及（这份变更动的是身份库", body["confirm"]["model_groups"])
        self.assertEqual(body["confirm"]["reload"], "不需要重载")
        self.assertTrue(body["confirm"]["confirmable"])
        self.assertEqual(
            body["reauth"], {"required": True, "ops": ["key.revoke"], "ttl_seconds": 300}
        )
        token = body["change_token"]
        self.assertTrue(token)
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="批量预览/取消"
        )

        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self._assert_redacted(applied.text, "批量应用响应")
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(applied.json()["reload"], {"called": False, "ok": None, "detail": None})
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

        self.assertEqual(self._key_row("k-a-active-1")[1], 0)
        self.assertEqual(self._key_row("k-a-active-2")[1], 0)
        audit = self._audit_rows()
        self.assertEqual(len(audit), 1, "多把批量吊销只留一条审计记录")
        self._assert_redacted(self._audit_text(), "批量审计记录")
        entry = audit[0]
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["category"], "key")
        self.assertEqual(entry["scope"], "org-a")
        self.assertEqual(entry["reason"], "页面批量吊销")
        self.assertEqual(
            json.loads(entry["ops_json"]),
            [
                {"op": "key.revoke", "id": "k-a-active-1"},
                {"op": "key.revoke", "id": "k-a-active-2"},
            ],
        )
        self.assertEqual(
            json.loads(entry["changes_json"]),
            [
                {"op": "key.revoke", "id": "k-a-active-1", "diff": {"enabled": [True, False]}},
                {"op": "key.revoke", "id": "k-a-active-2", "diff": {"enabled": [True, False]}},
            ],
        )
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        self._assert_redacted(listed.text, "密钥列表")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-a-active-1"]["status"], "revoked")
        self.assertEqual(rows["k-a-active-2"]["status"], "revoked")
        self.assertEqual(rows["k-a-team-1"]["status"], "active", "未选中的启用中密钥不受影响")

    # ── AC-2：权限与范围 ────────────────────────────────────────────────────

    async def test_ac2_no_key_write_batch_and_apply_rejected_zero_change(self) -> None:
        keys_before = self._keys_snapshot()
        for role, account_id in self.no_write_ids.items():
            with self.subTest(role=role):
                self._as(account_id, account_id, "internal")
                planned = await self._plan(
                    "k-a-active-1", "k-a-active-2", reason=f"{role} 直接提交批量吊销"
                )
                self.assertEqual(planned.status_code, 403, planned.text)
                body = planned.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "key.write")
                self.assertNotIn("change_token", body)
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="无 key.write 直接提交批量吊销",
        )
        self.assertEqual(self._plan_calls(), [], "无权限在计划入口被拒，不调用网关预览")

        # 有权限账号预览后，无权限账号拿同一令牌直接应用也被拒且零变化。
        self._as_root()
        planned = await self._plan("k-a-active-1", "k-a-active-2", reason="跨账号令牌")
        token = planned.json()["change_token"]
        self.assertTrue(token)
        self._as(self.no_write_ids["internal_readonly"], "readonly251", "internal")
        denied = await self._apply(token)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["action"], "key.write")
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="无权限直接应用"
        )

        # 权限矩阵与二次验证清单不变：没有新增批量动作，key.revoke 仍归 key.write。
        self.assertEqual(main.actions_for_ops([{"op": "key.revoke", "id": "k-a-active-1"}]), ["key.write"])
        for action in perm.ACTIONS:
            self.assertNotRegex(action, r"batch|bulk", action)
        self.assertEqual(perm.MATRIX_ZH["key.write"]["platform_admin"], "允许")
        self.assertEqual(perm.MATRIX_ZH["key.write"]["org_admin"], "仅绑定范围")
        self.assertEqual(perm.MATRIX_ZH["key.write"]["org_member"], "仅绑定范围")
        self.assertEqual(perm.MATRIX_ZH["key.write"]["ops"], "禁止")
        self.assertEqual(perm.MATRIX_ZH["key.write"]["cost_admin"], "禁止")
        self.assertEqual(perm.MATRIX_ZH["key.write"]["internal_readonly"], "禁止")
        self.assertIn("key.revoke", main.SENSITIVE_CHANGE_OPS)
        self.assertEqual(main.REAUTH_TTL_SECONDS, 300)
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_revoke"], "key.write")

    async def test_ac2_bound_org_admin_batch_success_and_mixed_cross_org_rejected_zero_change(self) -> None:
        self._as(self.orgadmin_id, "orgadmin251", "external")
        allowed = await self._plan("k-a-active-1", "k-a-active-2", reason="组织管理员本组织批量")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        body = allowed.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertTrue(body["change_token"])
        applied = await self._apply_with_password(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-a-active-1")[1], 0)
        self.assertEqual(self._key_row("k-a-active-2")[1], 0)
        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["actor"], self.orgadmin_id)
        self.assertEqual(audit[0]["category"], "key")
        self.assertEqual(len(json.loads(audit[0]["changes_json"])), 2)

        keys_before = self._keys_snapshot()
        plan_calls_before = len(self._plan_calls())
        apply_calls_before = len(self._apply_calls())
        # 混合集合：一把范围内仍启用 + 一把范围外 → 整单 403 out_of_scope，不部分吊销。
        mixed = await self._plan(
            "k-a-team-3", "k-b-active", reason="组织管理员混合跨组织吊销"
        )
        self.assertEqual(mixed.status_code, 403, mixed.text)
        mixed_body = mixed.json()
        self.assertEqual(mixed_body["error"], "forbidden")
        self.assertEqual(mixed_body["action"], "key.write")
        self.assertEqual(mixed_body["reason"], "out_of_scope")
        self.assertEqual(mixed_body["message"], OUT_OF_SCOPE_MESSAGE)
        self.assertEqual(len(self._plan_calls()), plan_calls_before, "整单拒绝不调用网关预览")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=1,
            apply_calls_before=apply_calls_before,
            label="组织管理员混合跨范围吊销",
        )
        self.assertEqual(self._key_row("k-a-team-3")[1], 1, "范围内的目标也不得被部分吊销")
        self.assertEqual(self._key_row("k-b-active")[1], 1)

        # 跨范围与不存在密钥同 403 同文案，不泄露范围外存在性。
        ghost = await self._plan("k-missing-251", reason="不存在密钥")
        cross = await self._plan("k-b-active", reason="跨组织单把")
        self.assertEqual(ghost.status_code, 403, ghost.text)
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json(), ghost.json(), "跨范围与不存在同 403 同响应体")
        self.assertEqual(cross.json()["reason"], "out_of_scope")
        self.assertEqual(cross.json()["message"], OUT_OF_SCOPE_MESSAGE)

    async def test_ac2_bound_team_admin_batch_success_and_cross_team_rejected_zero_change(self) -> None:
        self._as(self.teamlead_id, "teamlead251", "external")
        allowed = await self._plan("k-a-team-1", "k-a-team-2", reason="团队管理员本团队批量")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        body = allowed.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        applied = await self._apply_with_password(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-a-team-1")[1], 0)
        self.assertEqual(self._key_row("k-a-team-2")[1], 0)
        self.assertEqual(len(self._audit_rows()), 1)

        keys_before = self._keys_snapshot()
        plan_calls_before = len(self._plan_calls())
        for label, key_id in (
            ("同组织个人密钥", "k-a-active-1"),
            ("跨团队密钥", "k-b-active"),
            ("不存在密钥", "k-missing-251"),
        ):
            with self.subTest(label=label):
                denied = await self._plan("k-a-team-3", key_id, reason=label)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["error"], "forbidden")
                self.assertEqual(denied.json()["reason"], "out_of_scope")
                self.assertEqual(denied.json()["message"], OUT_OF_SCOPE_MESSAGE)
        self.assertEqual(len(self._plan_calls()), plan_calls_before, "混合集合整单拒绝不调用网关")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=1,
            apply_calls_before=1,
            label="团队管理员混合跨范围吊销",
        )
        self.assertEqual(self._key_row("k-a-team-3")[1], 1, "范围内目标不得被部分吊销")

    async def test_ac2_platform_admin_batch_full_scope_success(self) -> None:
        self._as_root()
        planned = await self._plan(
            "k-a-active-1", "k-b-active", reason="平台超管跨组织批量"
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertEqual(
            sorted(org["org_id"] for org in body["impact"]["organizations"]),
            ["org-a", "org-b"],
        )
        applied = await self._apply_with_password(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-a-active-1")[1], 0)
        self.assertEqual(self._key_row("k-b-active")[1], 0)
        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["category"], "key")
        self.assertEqual(set(audit[0]["scope"].split(",")), {"org-a", "org-b"})
        self.assertEqual(len(json.loads(audit[0]["changes_json"])), 2)
        self._assert_redacted(self._audit_text(), "平台超管批量审计")

    # ── AC-3：上限、幂等、不存在、不可逆与二次验证 ──────────────────────────

    async def test_ac3_over_limit_ops_rejected_422_and_boundary_50_allowed(self) -> None:
        self._as_root()
        keys_before = self._keys_snapshot()
        too_many = [{"op": "key.revoke", "id": f"k-over-{index:02d}"} for index in range(51)]
        rejected = await self._plan_ops(too_many, reason="超过 50 条")
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(rejected.json()["error"], "invalid_ops")
        self.assertEqual(rejected.json()["detail"], "ops 必须是 1–50 条操作")
        self.assertNotIn("change_token", rejected.json())
        self.assertEqual(self.plans, {}, "超限不得签发变更令牌或写入计划表")
        self.assertEqual(len(self._plan_calls()), 0, "超限在网关预览前被拒")
        self.assertEqual(len(self._apply_calls()), 0)
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="超过 50 条"
        )

        # 造 50 把启用中密钥：恰好 50 条放行（全局 1–50 限制来源 docs/design/251 第三节与 /api/change/plan）。
        conn = sqlite3.connect(self.keys)
        try:
            for index in range(50):
                conn.execute(
                    "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,"
                    " created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,"
                    " team_id, project_id, agent_id, is_service_account)"
                    " VALUES (?, 't1', ?, 1, NULL, ?, ?, '', NULL, 0, '', 'sub-1', 'org-a',"
                    " NULL, NULL, NULL, 0)",
                    (
                        f"k-bulk-{index:02d}",
                        f"HASH-FIXTURE-SENTINEL-251-BULK-{index:02d}",
                        f"agw-test251-bulk-{index:02d}",
                        self.created,
                    ),
                )
            conn.commit()
        finally:
            conn.close()
        boundary_ops = [{"op": "key.revoke", "id": f"k-bulk-{index:02d}"} for index in range(50)]
        boundary = await self._plan_ops(boundary_ops, reason="恰好 50 条")
        self.assertEqual(boundary.status_code, 200, boundary.text)
        boundary_body = boundary.json()
        self.assertTrue(boundary_body["report"]["ok"], boundary_body["report"])
        self.assertEqual(len(boundary_body["report"]["changes"]), 50)
        self.assertTrue(boundary_body["change_token"])
        self.assertIn(boundary_body["change_token"], self.plans)

        # 45 把启用中（页面过滤掉 10 个忽略项后提交 45 条）：不受 50 上限拦截。
        partial = await self._plan_ops(boundary_ops[:45], reason="45 把启用中")
        self.assertEqual(partial.status_code, 200, partial.text)
        self.assertTrue(partial.json()["report"]["ok"], partial.json()["report"])
        self.assertEqual(len(partial.json()["report"]["changes"]), 45)
        self.assertTrue(partial.json()["change_token"])

    async def test_ac3_direct_submit_revoked_target_idempotent_empty_diff_audit(self) -> None:
        self._as_root()
        row_before = self._key_row("k-a-revoked")
        planned = await self._plan("k-a-revoked", reason="直接提交已吊销目标")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        change = body["report"]["changes"][0]
        self.assertEqual(change["op"], "key.revoke")
        self.assertIs(change["before"]["enabled"], False)
        self.assertIs(change["after"]["enabled"], False)
        self.assertIs(body["impact"]["key_ops"][0]["enabled_before"], False)
        self.assertTrue(body["confirm"]["confirmable"])
        self.assertIs(body["reauth"]["required"], True)
        token = body["change_token"]
        self.assertTrue(token)

        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(self._key_row("k-a-revoked"), row_before, "重复吊销不产生数据变化")
        audit = self._audit_rows()
        self.assertEqual(len(audit), 1, "重复吊销照常记一条变更审计")
        entry = audit[0]
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["category"], "key")
        self.assertEqual(entry["reason"], "直接提交已吊销目标")
        self.assertEqual(
            json.loads(entry["changes_json"]),
            [{"op": "key.revoke", "id": "k-a-revoked", "diff": {}}],
            "重复吊销的审计差异为空",
        )
        self._assert_redacted(self._audit_text(), "重复吊销审计")
        detail = await self.client.get("/api/keys/k-a-revoked")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["key"]["status"], "revoked")

    async def test_ac3_nonexistent_and_mixed_missing_whole_rejected_zero_change(self) -> None:
        self._as_root()
        keys_before = self._keys_snapshot()

        planned = await self._plan("k-missing-251", reason="不存在密钥")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertFalse(body["report"]["ok"], "不存在的密钥预览被拒")
        self.assertTrue(
            any("密钥不存在：k-missing-251" in error for error in body["report"]["errors"]),
            body["report"],
        )
        self.assertIsNone(body["report"]["changes"][0]["before"])
        self.assertIsNone(body["report"]["changes"][0]["after"])
        self.assertIsNone(body["change_token"], "被拒计划不得签发 change_token")
        self.assertFalse(body["confirm"]["confirmable"])
        self.assertEqual(self.plans, {}, "被拒计划不得写入内存计划表")
        self.assertEqual(len(self._plan_calls()), 1)
        self.assertEqual(len(self._apply_calls()), 0)
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="不存在密钥预览"
        )

        # 混合有效与不存在目标：整单拒绝，有效目标不被吊销。
        mixed = await self._plan("k-a-active-1", "k-missing-251", reason="混合不存在目标")
        self.assertEqual(mixed.status_code, 200, mixed.text)
        mixed_body = mixed.json()
        self.assertFalse(mixed_body["report"]["ok"], "混合集合含不存在目标整单被拒")
        self.assertTrue(
            any("密钥不存在：k-missing-251" in error for error in mixed_body["report"]["errors"]),
            mixed_body["report"],
        )
        self.assertIsNone(mixed_body["change_token"])
        self.assertEqual(self.plans, {})
        self.assertEqual(len(self._plan_calls()), 2)
        self.assertEqual(len(self._apply_calls()), 0)
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="混合不存在目标"
        )
        self.assertEqual(self._key_row("k-a-active-1")[1], 1, "有效目标不得被部分吊销")

    async def test_ac3_revoke_is_irreversible_unblock_cannot_restore_active(self) -> None:
        self._as_root()
        planned = await self._plan("k-a-active-1", reason="吊销后验证不可逆")
        applied = await self._apply_with_password(planned.json()["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-a-active-1")[1], 0)
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-a-active-1"]["status"], "revoked")

        unblock_plan = await self._plan_ops(
            [{"op": "key.unblock", "id": "k-a-active-1"}], reason="吊销后解封"
        )
        self.assertEqual(unblock_plan.status_code, 200, unblock_plan.text)
        unblock_body = unblock_plan.json()
        self.assertTrue(unblock_body["report"]["ok"], unblock_body["report"])
        self.assertEqual(unblock_body["report"]["changes"][0]["op"], "key.unblock")
        self.assertIs(unblock_body["report"]["changes"][0]["before"]["enabled"], False)
        self.assertIs(unblock_body["report"]["changes"][0]["after"]["enabled"], False)
        unblocked = await self._apply_with_password(unblock_body["change_token"])
        self.assertEqual(unblocked.status_code, 200, unblocked.text)

        row = self._key_row("k-a-active-1")
        self.assertEqual(row[1], 0, "解封只清封禁标志，不能把吊销恢复为启用中")
        self.assertEqual(row[9], 0)
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-a-active-1"]["status"], "revoked", "吊销不可逆")
        self.assertEqual(len(self._audit_rows()), 2)
        # 吊销不可逆：解封只清封禁标志，没有恢复启用中的动作。
        self.assertEqual(rows["k-a-active-1"]["status"], "revoked")

    async def test_ac3_reauth_cancel_missing_wrong_expired_reused_zero_change(self) -> None:
        self._as_root()
        keys_before = self._keys_snapshot()

        plan_a = await self._plan("k-a-active-1", reason="二次验证-计划A")
        plan_b = await self._plan("k-a-active-2", reason="二次验证-计划B")
        self.assertEqual(plan_a.status_code, 200, plan_a.text)
        self.assertEqual(plan_b.status_code, 200, plan_b.text)
        body_a = plan_a.json()
        body_b = plan_b.json()
        self.assertEqual(
            body_a["reauth"], {"required": True, "ops": ["key.revoke"], "ttl_seconds": 300}
        )
        token_a = body_a["change_token"]
        token_b = body_b["change_token"]
        self.assertTrue(token_a and token_b)

        # 取消预览：不调用应用，零变化。
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="取消预览"
        )

        # 缺二次验证凭据：403，计划未被消耗，零变化。
        missing = await self._apply(token_a)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["message"], "敏感操作需要输入当前密码再次验证。")
        self.assertIn(token_a, self.plans, "未通过二次验证的计划不得被消耗")
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="缺二次验证"
        )

        # 错误二次验证凭据：403 零变化。
        invalid = await self._apply(token_a, proof="bad-reauth-251")
        self.assertEqual(invalid.status_code, 403, invalid.text)
        self.assertEqual(invalid.json()["error"], "reauth_invalid")
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="错二次验证凭据"
        )

        # 错误当前密码：401；仅记录既有 reauth_failed 认证事件，不是变更审计，零变化。
        wrong = await self._reauth(token_a, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self._assert_redacted(wrong.text, "错误二次验证响应")
        failed_events = self.store.list_auth_events(limit=20, event="reauth_failed")
        self.assertEqual(len(failed_events), 1)
        self.assertEqual(self._audit_rows(), [], "认证事件不是变更审计")
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="错误当前密码"
        )

        # 正确二次验证后，拿 A 计划的凭证去应用 B 计划：上下文不匹配被拒且零变化。
        reauthed_a = await self._reauth(token_a)
        self.assertEqual(reauthed_a.status_code, 200, reauthed_a.text)
        proof_a = reauthed_a.json()["reauth_token"]
        self.assertTrue(proof_a)
        cross = await self._apply(token_b, proof=proof_a)
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json()["error"], "reauth_scope_mismatch")
        self.assertEqual(
            cross.json()["message"], "二次验证与这份变更计划不匹配，请重新验证。"
        )
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="跨计划二次验证"
        )

        # 模拟应用阶段失败：计划令牌未消耗，但二次验证凭证已被一次性消费。
        self._set_fail_apply([body_a["change_id"]])
        failed = await self._apply(token_a, proof=proof_a)
        self.assertEqual(failed.status_code, 422, failed.text)
        self.assertFalse(failed.json()["report"]["ok"])
        self.assertIn(token_a, self.plans, "应用失败不消耗计划令牌")
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=1, label="应用失败"
        )

        # 同一凭证重复使用：reauth_consumed，零变化。
        self._set_fail_apply([])
        reused = await self._apply(token_a, proof=proof_a)
        self.assertEqual(reused.status_code, 403, reused.text)
        self.assertEqual(reused.json()["error"], "reauth_consumed")
        self.assertEqual(
            reused.json()["message"], "这次二次验证已经用过，请重新输入当前密码。"
        )
        await self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=1, label="重复使用二次验证"
        )

        # 重新验证后应用成功并落一条审计。
        reauthed_a2 = await self._reauth(token_a)
        self.assertEqual(reauthed_a2.status_code, 200, reauthed_a2.text)
        proof_a2 = reauthed_a2.json()["reauth_token"]
        applied_a = await self._apply(token_a, proof=proof_a2)
        self.assertEqual(applied_a.status_code, 200, applied_a.text)
        self.assertEqual(applied_a.json()["exit_code"], 0)
        self.assertEqual(self._key_row("k-a-active-1")[1], 0)
        self.assertEqual(len(self._audit_rows()), 1)

        # 计划令牌一次性：同一令牌再次应用被拒且零变化。
        keys_after_a = self._keys_snapshot()
        again = await self._apply(token_a, proof=proof_a2)
        self.assertEqual(again.status_code, 422, again.text)
        self.assertEqual(again.json()["error"], "change_token_used")
        await self._assert_zero_change(
            keys_before=keys_after_a,
            audit_before=1,
            apply_calls_before=2,
            label="计划令牌重复使用",
        )

        # 过期二次验证凭证（不写死日期：把未消耗凭证的到期时刻置为已过去的 Unix 秒）。
        reauthed_b = await self._reauth(token_b)
        self.assertEqual(reauthed_b.status_code, 200, reauthed_b.text)
        proof_b = reauthed_b.json()["reauth_token"]
        conn = sqlite3.connect(self.admin)
        try:
            conn.execute(
                "UPDATE admin_reauth_tokens SET expires_at = 1 WHERE consumed_at IS NULL"
            )
            conn.commit()
        finally:
            conn.close()
        expired = await self._apply(token_b, proof=proof_b)
        self.assertEqual(expired.status_code, 403, expired.text)
        self.assertEqual(expired.json()["error"], "reauth_expired")
        self.assertEqual(
            expired.json()["message"], "二次验证已过期，请重新输入当前密码。"
        )
        self.assertIn(token_b, self.plans)
        await self._assert_zero_change(
            keys_before=keys_after_a,
            audit_before=1,
            apply_calls_before=2,
            label="过期二次验证",
        )

        # 过期后重新验证：应用成功，另一把吊销。
        reauthed_b2 = await self._reauth(token_b)
        self.assertEqual(reauthed_b2.status_code, 200, reauthed_b2.text)
        applied_b = await self._apply(token_b, proof=reauthed_b2.json()["reauth_token"])
        self.assertEqual(applied_b.status_code, 200, applied_b.text)
        self.assertEqual(applied_b.json()["exit_code"], 0)
        self.assertEqual(self._key_row("k-a-active-2")[1], 0)
        self.assertEqual(len(self._audit_rows()), 2)

    # ── AC-4：两线一致、对话边界与权限/二次验证失败一致 ─────────────────────

    async def test_ac4_page_batch_and_chat_single_same_semantics_and_no_batch_chat_tools(self) -> None:
        # 对话写注册表：只有单把 key_revoke（单字段 id），无批量工具或批量表单。
        self.assertEqual(chat_write.WRITE_KINDS["key_revoke"]["op"], "key.revoke")
        self.assertEqual(
            set(chat_write.WRITE_KINDS["key_revoke"]["properties"]), {"id"}
        )
        self.assertEqual(
            chat_write.WRITE_KINDS["key_revoke"]["properties"]["id"].get("type"), "string"
        )
        for kind in chat_write.WRITE_KINDS:
            self.assertNotRegex(kind, r"(batch|bulk|multi)", f"不得新增批量写表单：{kind}")
        write_names = [item["function"]["name"] for item in chat_write.tool_schemas()]
        read_names = [item["function"]["name"] for item in chat_tools.tool_schemas()]
        revoke_tools = sorted(
            name for name in write_names + read_names if "revoke" in name
        )
        self.assertEqual(
            revoke_tools, ["propose_key_revoke"], "对话只有单把 propose_key_revoke，无批量吊销工具"
        )
        for name in write_names + read_names:
            self.assertNotRegex(
                name, r"(batch|bulk|multi).*revoke|revoke.*(batch|bulk|multi)", name
            )
        proposed = chat_write.propose("key_revoke", {"id": "k-a-active-1"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(
            [field["name"] for field in proposed["form"]["fields"]], ["id", "key_prefix"]
        )
        batch_arg = chat_write.propose(
            "key_revoke", {"ids": ["k-a-active-1", "k-a-active-2"]}
        )
        self.assertFalse(batch_arg["ok"], "单把 key_revoke 表单不接受批量参数")
        self.assertIn("要给密钥编号", batch_arg["error"])
        via_tool = chat_routes.run_tool(
            "propose_key_revoke", {"ids": ["k-a-active-1"]}, role="platform_admin"
        )
        self.assertFalse(via_tool["ok"], via_tool)

        # chat.use 矩阵不变：组织角色与机器账号无对话入口。
        for role in ("org_admin", "org_member", "internal_member", "machine"):
            with self.subTest(role=role):
                self.assertFalse(perm.evaluate(role, "chat.use", bound=True).allowed, role)
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            with self.subTest(role=role):
                self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)

        # 页面批量（两条 key.revoke）与对话单把（带 key_revoke 表单）同一计划/确认/二次验证/审计语义。
        self._as_root()
        page_plan = await self._plan_ops(
            [
                {"op": "key.revoke", "id": "k-a-active-1"},
                {"op": "key.revoke", "id": "k-a-active-2"},
            ],
            reason="页面批量吊销",
        )
        self.assertEqual(page_plan.status_code, 200, page_plan.text)
        page_body = page_plan.json()
        chat_plan = await self._plan_ops(
            [{"op": "key.revoke", "id": "k-a-team-1"}],
            form={
                "kind": "key_revoke",
                "values": {"id": "k-a-team-1", "key_prefix": PREFIX_TEAM_1},
            },
            reason="对话单把吊销",
        )
        self.assertEqual(chat_plan.status_code, 200, chat_plan.text)
        chat_body = chat_plan.json()

        for field in ("ok", "errors", "reload_required"):
            self.assertEqual(page_body["report"][field], chat_body["report"][field], field)
        self.assertEqual(page_body["report"]["ok"], True)
        self.assertIs(page_body["report"]["reload_required"], False)
        self.assertIs(chat_body["report"]["reload_required"], False)
        self.assertEqual(page_body["reauth"], chat_body["reauth"])
        self.assertEqual(
            page_body["reauth"], {"required": True, "ops": ["key.revoke"], "ttl_seconds": 300}
        )
        self.assertEqual(page_body["confirm"]["reload"], "不需要重载")
        self.assertEqual(chat_body["confirm"]["reload"], "不需要重载")
        self.assertEqual(page_body["confirm"]["model_groups"], chat_body["confirm"]["model_groups"])
        self.assertEqual(page_body["impact"]["key_ops"][0]["op"], "key.revoke")
        self.assertEqual(chat_body["impact"]["key_ops"][0]["op"], "key.revoke")
        self._assert_redacted(page_plan.text, "页面批量计划")
        self._assert_redacted(chat_plan.text, "对话单把计划")

        page_applied = await self._apply_with_password(page_body["change_token"])
        chat_applied = await self._apply_with_password(chat_body["change_token"])
        self.assertEqual(page_applied.status_code, 200, page_applied.text)
        self.assertEqual(chat_applied.status_code, 200, chat_applied.text)
        self.assertEqual(page_applied.json()["exit_code"], 0)
        self.assertEqual(chat_applied.json()["exit_code"], 0)
        self.assertEqual(page_applied.json()["reload"]["called"], False)
        self.assertEqual(chat_applied.json()["reload"]["called"], False)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self._assert_redacted(page_applied.text, "页面批量应用")
        self._assert_redacted(chat_applied.text, "对话单把应用")

        audit = self._audit_rows()
        self.assertEqual(len(audit), 2, "两线各应用一次，各留一条审计")
        self._assert_redacted(self._audit_text(), "两线审计")
        page_entry, chat_entry = audit
        for entry in (page_entry, chat_entry):
            self.assertEqual(entry["result"], "applied")
            self.assertEqual(entry["category"], "key")
            self.assertEqual(entry["scope"], "org-a")
        self.assertEqual(
            json.loads(page_entry["changes_json"]),
            [
                {"op": "key.revoke", "id": "k-a-active-1", "diff": {"enabled": [True, False]}},
                {"op": "key.revoke", "id": "k-a-active-2", "diff": {"enabled": [True, False]}},
            ],
        )
        self.assertEqual(
            json.loads(chat_entry["changes_json"]),
            [{"op": "key.revoke", "id": "k-a-team-1", "diff": {"enabled": [True, False]}}],
        )
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        for key_id in ("k-a-active-1", "k-a-active-2", "k-a-team-1"):
            self.assertEqual(rows[key_id]["status"], "revoked", key_id)

    async def test_ac4_permission_and_reauth_failures_zero_change_both_lines(self) -> None:
        # 越权：页面批量（混合含范围外）与对话单把（带表单）整单 403 同文案、零变化。
        self._as(self.orgadmin_id, "orgadmin251", "external")
        keys_before = self._keys_snapshot()
        page_mixed = await self._plan_ops(
            [
                {"op": "key.revoke", "id": "k-a-active-1"},
                {"op": "key.revoke", "id": "k-b-active"},
            ],
            reason="页面批量越权",
        )
        self.assertEqual(page_mixed.status_code, 403, page_mixed.text)
        self.assertEqual(page_mixed.json()["reason"], "out_of_scope")
        self.assertEqual(page_mixed.json()["message"], OUT_OF_SCOPE_MESSAGE)
        ghost = await self._plan_ops(
            [{"op": "key.revoke", "id": "k-missing-251"}], reason="不存在密钥"
        )
        chat_cross = await self._plan_ops(
            [{"op": "key.revoke", "id": "k-b-active"}],
            form={"kind": "key_revoke", "values": {"id": "k-b-active", "key_prefix": "agw-test251-b1"}},
            reason="对话单把越权",
        )
        self.assertEqual(chat_cross.status_code, 403, chat_cross.text)
        self.assertEqual(chat_cross.json(), ghost.json(), "对话线与页面线越权与不存在同 403 同文案")
        self.assertEqual(chat_cross.json()["message"], OUT_OF_SCOPE_MESSAGE)
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="组织管理员两线越权",
        )

        # 无 key.write：带对话表单直接提交也按 key.write 拒绝、零变化。
        self._as(self.no_write_ids["internal_readonly"], "readonly251", "internal")
        no_write_chat = await self._plan_ops(
            [{"op": "key.revoke", "id": "k-a-active-1"}],
            form={"kind": "key_revoke", "values": {"id": "k-a-active-1"}},
            reason="无权限对话提交",
        )
        self.assertEqual(no_write_chat.status_code, 403, no_write_chat.text)
        self.assertEqual(no_write_chat.json()["error"], "forbidden")
        self.assertEqual(no_write_chat.json()["action"], "key.write")
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="无 key.write 对话线提交",
        )
        self.assertEqual(self._plan_calls(), [], "越权/无权限均在网关预览前被拒")

        # 二次验证失败两线零变化且错误码/文案一致：缺凭据、错凭据。
        self._as_root()
        page_plan = await self._plan(
            "k-a-active-1", "k-a-active-2", reason="两线二次验证-页面"
        )
        chat_plan = await self._plan_ops(
            [{"op": "key.revoke", "id": "k-a-team-1"}],
            form={"kind": "key_revoke", "values": {"id": "k-a-team-1", "key_prefix": PREFIX_TEAM_1}},
            reason="两线二次验证-对话",
        )
        self.assertEqual(page_plan.status_code, 200, page_plan.text)
        self.assertEqual(chat_plan.status_code, 200, chat_plan.text)
        for label, planned in (("页面批量", page_plan), ("对话单把", chat_plan)):
            with self.subTest(line=label):
                token = planned.json()["change_token"]
                self.assertTrue(token)
                missing = await self._apply(token)
                self.assertEqual(missing.status_code, 403, (label, missing.text))
                self.assertEqual(missing.json()["error"], "reauth_required")
                self.assertEqual(
                    missing.json()["message"], "敏感操作需要输入当前密码再次验证。"
                )
                invalid = await self._apply(token, proof="bad-reauth-251")
                self.assertEqual(invalid.status_code, 403, (label, invalid.text))
                self.assertEqual(invalid.json()["error"], "reauth_invalid")
                self.assertEqual(
                    invalid.json()["message"], "二次验证无效，请重新输入当前密码。"
                )
        self.assertEqual(len(self._plan_calls()), 2)
        await self._assert_zero_change(
            keys_before=keys_before,
            audit_before=0,
            apply_calls_before=0,
            label="两线二次验证失败",
        )


if __name__ == "__main__":
    unittest.main()
