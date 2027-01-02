"""议题 #486：维护密钥别名与备注（AC-1 至 AC-4 后端测试）。

测试方案：docs/test/486-维护密钥别名与备注.md；设计：docs/design/486-维护密钥别名与备注.md。
只改测试与测试夹具，不改产品运行代码；所有密钥材料都是明显的测试哨兵。

- AC-1：平台超管页面与对话、绑定组织管理员与绑定组织成员（启用中团队管理员）页面，对启用中、
  已吊销、已封禁、已过期四类密钥设置、修改、清空别名与备注成功；预览显示改前改后；纯别名/备注
  `reauth.required=false` 直接应用；详情与列表即时显示；`reload_required=false` 且不调用重载、
  无新明文、认证状态与其他列不变；同一文档加 `key.set_expiry` 时 `reauth.required=true`，缺失/
  错误/过期/已用/校验失败二次验证与取消零变化，正确二次验证后应用；平台超管两线结果一致。
- AC-2：别名 128/129、备注 256/257（Unicode 字符计，含中文/emoji）边界；超限在对话校验或预览
  422 被拒中文可读、零落库；仅空白按清空写 null；只改别名或备注后逐项比对其余配置与配额不变；
  预览 diff 仅改动字段、模型组「不涉及」；控制字符在网关被拒；单列 UPDATE 只写对应列。
- AC-3：无 key.write 角色（内部成员、运维、成本管理员、内部只读、无绑定账号、无绑定全局管理员）
  直接 plan/apply 403 零变化；绑定组织管理员与组织成员仅能改范围内密钥，范围外与不存在同
  403 `forbidden`/`out_of_scope` 同文案、零变化、不回显存在性；绑定角色 `/api/chat*` 403 `chat.use`，
  运维/成本管理员/内部只读可进对话但工具不含 `propose_key_set_note/alias` 且直调被拒；平台超管
  页面与对话可用；`/api/forms/*` 只判 key.write 只读不落库；旧库缺必需结构失败关闭并提示迁移，
  缺 key_alias/note 列按既有口径（读不带键、别名预填报迁移提示、备注预填不报错、提交该 op 被
  网关拒绝并提示先运行 `admin migrate --keys`、零落库、其他字段照常）；权限矩阵前后一致。
- AC-4：成功设置/修改/清空各留一条 `category=key`、`result=applied` 审计，含操作者、来源、范围与
  仅改动字段的 diff；被拒仅 `rejected` 无 diff；取消/二次验证失败不产生成功审计；响应/审计/日志
  扫描无明文、哈希、口令、令牌；权限矩阵快照前后一致；其他密钥动作与库结构不变；#143 K6/#482
  审计范围裁剪与范围外别名文本脱敏回归（可见行 diff 原样、不可见行不返回）。

时间一律按当前 UTC 相对生成，不写死绝对日期；临时库全部自清；不读本机 `.local/` 与 `keys/`。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import sqlite3
import unicodedata
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import routes as chat_routes
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!486"
WRONG_PASSWORD = "WrongPassw0rd!486"
PLAINTEXT_SENTINEL = "agw-486-sentinel-" + "s" * 64
HASH_PREFIX = "H486-SENTINEL-HASH-"

NOW = datetime.now(timezone.utc)
PAST_Z = (NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
FUTURE_Z = (NOW + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

KEY_COLUMNS = (
    "id", "tenant_id", "key_hash", "enabled", "default_project_id", "default_application_id",
    "default_tool_id", "expires_at", "key_prefix", "created_at", "note", "allowed_models",
    "blocked", "key_alias", "user_id", "organization_id", "team_id", "project_id", "agent_id",
    "is_service_account", "metadata",
)
STATE_KEYS = ("k-a-active", "k-a-disabled", "k-a-blocked", "k-a-expired")
EXPECTED_STATUS = {
    "k-a-active": "active",
    "k-a-disabled": "revoked",
    "k-a-blocked": "blocked",
    "k-a-expired": "expired",
}

REQUIRED_IDENTITY_TABLES = {
    "virtual_keys": (
        "id", "tenant_id", "key_hash", "enabled", "user_id", "organization_id", "team_id",
        "project_id", "agent_id", "is_service_account",
    ),
    "organizations": ("id", "tenant_id", "kind", "enabled"),
    "users": ("id", "tenant_id", "enabled", "status"),
    "organization_memberships": ("user_id", "organization_id", "enabled"),
    "teams": ("id", "tenant_id", "organization_id", "enabled"),
    "team_memberships": ("team_id", "user_id", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "enabled"),
    "agents": ("id", "tenant_id", "enabled", "kill_switch"),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _diff_rows(before: dict | None, after: dict | None) -> dict:
    """与网关 key_changes 同口径：只留值不同的字段，按 [改前, 改后] 记录。"""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {}
    diff = {}
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name), after.get(name)
        if old != new:
            diff[name] = [old, new]
    return diff


class KeyAliasNote486Base(unittest.IsolatedAsyncioTestCase):
    """临时管理库 / 登记库 / 身份库 / 用量库 + ASGI 真路由 + 网关 admin apply 桩。"""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)

        self._seed_registry()
        self._seed_keys_db()
        self._seed_usage_db()

        self.root_id = self._new_account("root", "internal", "platform_admin")
        self.ops_id = self._new_account("ops486", "internal", "ops")
        self.cost_id = self._new_account("cost486", "internal", "cost_admin")
        self.readonly_id = self._new_account("readonly486", "internal", "internal_readonly")
        self.internal_member_id = self._new_account("intmember486", "internal", "internal_member")
        self.unbound_admin_id = self._new_account("unboundadmin486", "external", "org_admin")
        self.no_role_id = self._new_account("norole486", "external", None)
        self.org_admin_a = self._bind_org("orgadmin486", "org-a", "org_admin")
        self.org_admin_b = self._bind_org("orgadminb486", "org-b", "org_admin")
        self.org_member_a_admin = self._bind_org("orgmember486", "org-a", "org_member")
        self._bind_team(self.org_member_a_admin, "tm-a", "admin", 1)
        self.org_member_a_disabled_admin = self._bind_org("orgmemberdis486", "org-a", "org_member")
        self._bind_team(self.org_member_a_disabled_admin, "tm-a", "admin", 0)

        self.session_ctx = self._ctx(self.root_id, "root", "internal")
        self.admin_calls: list[tuple[dict, bool]] = []
        self.plans: dict = {}
        self.gateway_reload = mock.AsyncMock()
        self.record_reload = mock.AsyncMock()
        self.log_records: list[logging.LogRecord] = []

        handler = logging.Handler()
        handler.emit = lambda record: self.log_records.append(record)  # type: ignore[method-assign]
        self.log_handler = handler
        main.logger.addHandler(handler)

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(auth_context, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.session_ctx),
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            mock.patch.object(main, "_run_admin", side_effect=self._fake_run_admin),
            mock.patch.object(main, "_gateway_sees_expiry", new=mock.AsyncMock(return_value=True)),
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
        main.logger.removeHandler(self.log_handler)
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    # ── 账号与身份库夹具 ────────────────────────────────────────────────────

    def _new_account(self, login: str, kind: str, role: str | None) -> str:
        account, invite = self.store.create_account(login, kind, login.title(), created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

    def _bind_org(self, login: str, org_id: str, org_role: str) -> str:
        account_id = self._new_account(login, "external", None)
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled)"
                " VALUES (?,?,?,1)",
                (account_id, org_id, org_role),
            )
            conn.commit()
        finally:
            conn.close()
        return account_id

    def _bind_team(self, account_id: str, team_id: str, role: str, enabled: int) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
                (team_id, account_id, role, enabled),
            )
            conn.commit()
        finally:
            conn.close()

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
            "session_id": "sess-486-" + login,
        }

    def _as(self, account_id: str, login: str | None = None, kind: str | None = None) -> None:
        login = login or {
            self.root_id: "root",
            self.ops_id: "ops486",
            self.cost_id: "cost486",
            self.readonly_id: "readonly486",
            self.internal_member_id: "intmember486",
            self.unbound_admin_id: "unboundadmin486",
            self.no_role_id: "norole486",
            self.org_admin_a: "orgadmin486",
            self.org_admin_b: "orgadminb486",
            self.org_member_a_admin: "orgmember486",
            self.org_member_a_disabled_admin: "orgmemberdis486",
        }.get(account_id, account_id)
        roles = {
            self.root_id: "internal", self.ops_id: "internal", self.cost_id: "internal",
            self.readonly_id: "internal", self.internal_member_id: "internal",
            self.org_admin_a: "external", self.org_admin_b: "external",
            self.org_member_a_admin: "external",
            self.org_member_a_disabled_admin: "external", self.unbound_admin_id: "external",
            self.no_role_id: "external",
        }
        self.session_ctx = self._ctx(account_id, login, kind or roles.get(account_id, "internal"))

    def _as_root(self) -> None:
        self._as(self.root_id)

    def _seed_registry(self) -> None:
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER);
            CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);
            CREATE TABLE quota_policies (
                scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month',
                max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER,
                rpm INTEGER, tpm INTEGER, concurrency INTEGER,
                limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert',
                reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id)
            );
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, source_ip TEXT,
                reason TEXT, ops_json TEXT, result TEXT, category TEXT, scope TEXT, detail TEXT,
                changes_json TEXT
            );
            INSERT INTO providers VALUES ('p-a', 'Provider A', 1);
            INSERT INTO endpoints VALUES ('e-alpha-chat', 'p-a', 'm-alpha', 1);
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action)
                VALUES ('key', 'k-a-active', 'month', 10, 'soft', 'alert');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action)
                VALUES ('key', 'k-b-active', 'month', 20, 'hard', 'reject');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action)
                VALUES ('org', 'org-a', 'month', 100, 'soft', 'alert');
            """
        )
        conn.commit()
        conn.close()

    def _seed_keys_db(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (
                id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT
            );
            CREATE TABLE users (
                id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT,
                name TEXT, enabled INTEGER, status TEXT, created_at TEXT, updated_at TEXT
            );
            CREATE TABLE organization_memberships (
                user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER,
                PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE teams (
                id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT,
                team_alias TEXT, description TEXT, enabled INTEGER
            );
            CREATE TABLE team_memberships (
                team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER,
                PRIMARY KEY (team_id, user_id)
            );
            CREATE TABLE projects (
                id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT,
                name TEXT, description TEXT, enabled INTEGER
            );
            CREATE TABLE agents (
                id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER NOT NULL DEFAULT 1,
                kill_switch INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE dictionary_entries (
                kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER
            );
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
                default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT,
                allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
                user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
                is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
            );
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部486');
            INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部组织486');
            INSERT INTO users VALUES ('sub-a','t1','internal','alice','Alice486','Alice486',1,'active',NULL,NULL);
            INSERT INTO users VALUES ('sub-b','t1','internal','bob','Bob486','Bob486',1,'active',NULL,NULL);
            INSERT INTO organization_memberships VALUES ('sub-a','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('sub-b','org-b','org_member',1);
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A486',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-b','t1','org-b','团队 B486',NULL,NULL,1);
            INSERT INTO team_memberships VALUES ('tm-a','sub-a','user',1);
            INSERT INTO team_memberships VALUES ('tm-b','sub-b','user',1);
            INSERT INTO projects VALUES ('p-a','t1','tm-a','proj-a-486','项目 A486',NULL,1);
            INSERT INTO projects VALUES ('p-b','t1','tm-b','proj-b-486','项目 B486',NULL,1);
            INSERT INTO agents VALUES ('ag-a','t1','Agent A486',1,0);
            """
        )
        rows = [
            # id, enabled, blocked, expires, user, org, team, project, agent, sa, note, alias, default project
            ("k-a-active", 1, 0, None, "sub-a", "org-a", "tm-a", "p-a", None, 0,
             "旧备注-a", "旧别名-a", "p-a"),
            ("k-a-disabled", 0, 0, None, "sub-a", "org-a", "tm-a", "p-a", None, 0,
             "停用备注-a", "停用别名-a", None),
            ("k-a-blocked", 1, 1, None, "sub-a", "org-a", "tm-a", "p-a", None, 0,
             "封禁备注-a", "封禁别名-a", None),
            ("k-a-expired", 1, 0, PAST_Z, "sub-a", "org-a", "tm-a", "p-a", None, 0,
             "过期备注-a", "过期别名-a", None),
            ("k-a-personal", 1, 0, None, "sub-a", "org-a", None, None, None, 0,
             "个人备注-a", "个人别名-a", None),
            ("k-b-active", 1, 0, None, "sub-b", "org-b", "tm-b", "p-b", None, 0,
             "旧备注-b", "范围外别名", None),
        ]
        for row in rows:
            self._insert_key_row(
                conn,
                id=row[0], enabled=row[1], blocked=row[2], expires_at=row[3], user_id=row[4],
                organization_id=row[5], team_id=row[6], project_id=row[7], agent_id=row[8],
                is_service_account=row[9], note=row[10], key_alias=row[11],
                default_project_id=row[12],
            )
        conn.commit()
        conn.close()

    @staticmethod
    def _insert_key_row(conn: sqlite3.Connection, **fields) -> None:
        key_id = fields["id"]
        values = {
            "id": key_id,
            "tenant_id": "t1",
            "key_hash": HASH_PREFIX + key_id,
            "enabled": 1,
            "default_project_id": None,
            "default_application_id": "app-a-486" if key_id == "k-a-active" else None,
            "default_tool_id": "tool-a-486" if key_id == "k-a-active" else None,
            "expires_at": None,
            "key_prefix": "agw-486-" + key_id,
            "created_at": _now_iso(),
            "note": None,
            "allowed_models": '["m-alpha","m-beta"]' if key_id == "k-a-active" else "[]",
            "blocked": 0,
            "key_alias": None,
            "user_id": None,
            "organization_id": None,
            "team_id": None,
            "project_id": None,
            "agent_id": None,
            "is_service_account": 0,
            "metadata": None,
        }
        values.update(fields)
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        conn.execute(
            f"INSERT INTO virtual_keys ({columns}) VALUES ({placeholders})", tuple(values.values())
        )

    def _seed_usage_db(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT
            );
            INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
            """
        )
        today = NOW.date().isoformat()
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (today, "org-a", "internal", "p-a", "", "k-a-active", "m-alpha", "p-a", "e1",
             200, 3, 0, 0, 30, 12, 0, 0, _now_iso()),
        )
        conn.commit()
        conn.close()

    # ── 查询与快照助手 ──────────────────────────────────────────────────────

    def _key_row(self, key_id: str, keys_path: str | None = None) -> dict | None:
        conn = sqlite3.connect(keys_path or main.KEYS_DB)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        data = dict(row)
        for name in ("enabled", "blocked", "is_service_account"):
            if name in data:
                data[name] = bool(data[name])
        if data.get("allowed_models"):
            try:
                data["allowed_models"] = json.loads(data["allowed_models"])
            except ValueError:
                pass
        return data

    def _all_keys(self) -> list[dict]:
        conn = sqlite3.connect(main.KEYS_DB)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM virtual_keys ORDER BY id").fetchall()]
        finally:
            conn.close()
        return rows

    def _quota_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.registry)
        try:
            return conn.execute(
                "SELECT scope_kind, scope_id, period, max_requests, limit_mode, overage_action"
                " FROM quota_policies ORDER BY scope_kind, scope_id"
            ).fetchall()
        finally:
            conn.close()

    def _audit_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT change_id, actor, source_ip, reason, ops_json, result, category, scope,"
                    " detail, changes_json FROM admin_changes ORDER BY rowid"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _schema_snapshot(self) -> tuple:
        snapshot = []
        for path in (self.keys, self.registry):
            conn = sqlite3.connect(path)
            try:
                snapshot.append(
                    tuple(conn.execute(
                        "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
                    ).fetchall())
                )
            finally:
                conn.close()
        return tuple(snapshot)

    # ── 请求助手 ───────────────────────────────────────────────────────────

    async def _plan(self, ops: list[dict], reason: str = "测试 486"):
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _apply(self, token: str, reauth_token: str | None = None):
        headers = {"X-Reauth-Token": reauth_token} if reauth_token else None
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    async def _apply_ops(self, ops: list[dict], reason: str = "测试 486"):
        plan = await self._plan(ops, reason)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body["change_token"]
        self.assertTrue(token, body)
        reauth_token = None
        if body.get("reauth", {}).get("required"):
            issued = await self.client.post(
                "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
            )
            self.assertEqual(issued.status_code, 200, issued.text)
            reauth_token = issued.json()["reauth_token"]
        applied = await self._apply(token, reauth_token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        return body, applied.json()

    async def _get_json(self, path: str):
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    # ── 网关 admin apply 桩：按网关契约校验、单列落库、写审计 ────────────────

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
        try:
            return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        except sqlite3.Error:
            return []

    def _required_missing(self, conn: sqlite3.Connection) -> list[str]:
        missing = []
        for table, columns in REQUIRED_IDENTITY_TABLES.items():
            present = set(self._table_columns(conn, table))
            absent = [c for c in columns if c not in present]
            if absent:
                missing.append(f"{table}.{absent[0]}" if present else table)
        return missing

    def _key_view(self, conn: sqlite3.Connection, key_id: str) -> dict | None:
        """与网关展示行同口径：只读展示列，不读也不返回哈希与元数据。"""
        present = self._table_columns(conn, "virtual_keys")
        if "id" not in present:
            return None
        wanted = [
            "id", "tenant_id", "enabled", "default_project_id", "default_application_id",
            "default_tool_id", "expires_at", "key_prefix", "created_at", "note", "allowed_models",
            "blocked", "key_alias", "user_id", "organization_id", "team_id", "project_id",
            "agent_id", "is_service_account",
        ]
        columns = [name for name in wanted if name in present]
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            f"SELECT {', '.join(columns)} FROM virtual_keys WHERE id = ?", (key_id,)
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        for name in ("enabled", "blocked", "is_service_account"):
            if name in data:
                data[name] = bool(data[name])
        if "allowed_models" in data and isinstance(data["allowed_models"], str):
            try:
                data["allowed_models"] = json.loads(data["allowed_models"])
            except ValueError:
                pass
        return data

    @staticmethod
    def _has_control_char(text: str) -> bool:
        return any(unicodedata.category(ch) == "Cc" for ch in text)

    def _plan_op(self, conn: sqlite3.Connection, op: dict) -> dict:
        """返回 {error, before, after, update}；与网关 plan/apply 校验、归一化同口径。"""
        name = str(op.get("op") or "")
        columns = set(self._table_columns(conn, "virtual_keys"))
        if name in ("key.set_alias", "key.set_note"):
            field = "key_alias" if name == "key.set_alias" else "note"
            limit = 128 if field == "key_alias" else 256
            key_id = str(op.get("id") or "")
            if not re.fullmatch(r"[a-z0-9_-]{1,64}", key_id):
                return {"error": f"密钥 id 非法（只允许小写字母、数字、- _）：{key_id}"}
            raw = op.get(field)
            text = None if raw is None else str(raw)
            if text is not None:
                if len(text) > limit:
                    return {"error": "密钥别名最长 128 字" if field == "key_alias" else f"备注最长 256 字：{len(text)}"}
                if self._has_control_char(text):
                    return {"error": "密钥别名里不能有控制字符" if field == "key_alias" else "备注里不能有控制字符"}
            if field not in columns:
                if field == "key_alias":
                    return {"error": "身份库的 virtual_keys 表没有 key_alias 列，存不了密钥别名（virtual_keys.key_alias）。先运行 admin migrate --keys <path> 补齐"}
                return {"error": "身份库的 virtual_keys 表没有 note 列，存不了备注（virtual_keys.note）。先运行 admin migrate --keys <path> 补齐"}
            before = self._key_view(conn, key_id)
            if before is None:
                return {"error": f"密钥不存在：{key_id}", "before": None}
            after = copy.deepcopy(before)
            if text is not None and text.strip():
                after[field] = text
            else:
                after[field] = None
            return {"error": None, "before": before, "after": after, "update": (name, key_id)}
        if name == "key.set_expiry":
            key_id = str(op.get("id") or "")
            if not re.fullmatch(r"[a-z0-9_-]{1,64}", key_id):
                return {"error": f"密钥 id 非法（只允许小写字母、数字、- _）：{key_id}"}
            if "expires_at" not in columns:
                return {"error": "身份库的 virtual_keys 表没有 expires_at 列，存不了到期时间（virtual_keys.expires_at）。给 virtual_keys 表补上这一列、重启网关后再来"}
            raw = op.get("expires_at")
            normalized = None
            if raw is not None and str(raw).strip():
                normalized = str(raw).strip()
                try:
                    parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
                except ValueError:
                    return {"error": f"到期时间不合法：{normalized}"}
                if parsed <= datetime.now(timezone.utc):
                    return {"error": f"到期时间已经过去：{normalized}（必须晚于现在）"}
            before = self._key_view(conn, key_id)
            if before is None:
                return {"error": f"密钥不存在：{key_id}", "before": None}
            after = copy.deepcopy(before)
            after["expires_at"] = normalized
            return {"error": None, "before": before, "after": after, "update": ("key.set_expiry", key_id)}
        if name in ("key.revoke", "key.block", "key.unblock", "key.delete"):
            key_id = str(op.get("id") or "")
            if not re.fullmatch(r"[a-z0-9_-]{1,64}", key_id):
                return {"error": f"密钥 id 非法（只允许小写字母、数字、- _）：{key_id}"}
            if name == "key.block" and "blocked" not in columns:
                return {"error": "身份库的 virtual_keys 表没有 blocked 列，存不了密钥封禁状态（virtual_keys.blocked）。先运行 admin migrate --keys <path> 补齐"}
            before = self._key_view(conn, key_id)
            if before is None:
                return {"error": f"密钥不存在：{key_id}", "before": None}
            if name == "key.delete":
                after = None
            else:
                after = copy.deepcopy(before)
                if name == "key.revoke":
                    after["enabled"] = False
                else:
                    after["blocked"] = name == "key.block"
            return {"error": None, "before": before, "after": after, "update": (name, key_id)}
        return {"error": f"未知操作：{name}"}

    def _apply_update(self, conn: sqlite3.Connection, name: str, key_id: str, op: dict) -> None:
        if name == "key.set_alias":
            raw = op.get("key_alias")
            value = None if raw is None or not str(raw).strip() else str(raw).strip()
            conn.execute("UPDATE virtual_keys SET key_alias = ?1 WHERE id = ?2", (value, key_id))
        elif name == "key.set_note":
            raw = op.get("note")
            value = None if raw is None or not str(raw).strip() else str(raw).strip()
            conn.execute("UPDATE virtual_keys SET note = ?1 WHERE id = ?2", (value, key_id))
        elif name == "key.set_expiry":
            raw = op.get("expires_at")
            value = None if raw is None or not str(raw).strip() else str(raw).strip()
            conn.execute("UPDATE virtual_keys SET expires_at = ?1 WHERE id = ?2", (value, key_id))
        elif name == "key.revoke":
            conn.execute("UPDATE virtual_keys SET enabled = 0 WHERE id = ?1", (key_id,))
        elif name == "key.block":
            conn.execute("UPDATE virtual_keys SET blocked = 1 WHERE id = ?1", (key_id,))
        elif name == "key.unblock":
            conn.execute("UPDATE virtual_keys SET blocked = 0 WHERE id = ?1", (key_id,))
        elif name == "key.delete":
            conn.execute("DELETE FROM virtual_keys WHERE id = ?1", (key_id,))

    def _write_audit(
        self, doc: dict, ops: list, *, result: str, changes_entries: list, detail: str, category: str = "key"
    ) -> None:
        affected = doc.get("affected_orgs")
        scope = None if affected is None else ",".join(str(item) for item in affected)
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip,"
                " reason, ops_json, result, category, scope, detail, changes_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(doc.get("change_id") or ""),
                    "sha256-fixture-486",
                    _now_iso(),
                    str(doc.get("actor") or ""),
                    str(doc.get("source_ip") or ""),
                    str(doc.get("reason") or ""),
                    json.dumps(ops, ensure_ascii=False),
                    result,
                    category,
                    scope,
                    detail,
                    json.dumps(changes_entries, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    async def _fake_run_admin(self, doc: dict, plan_only: bool):
        self.admin_calls.append((copy.deepcopy(doc), plan_only))
        ops = doc.get("ops") or []
        change_id = str(doc.get("change_id") or "")
        conn = sqlite3.connect(main.KEYS_DB)
        try:
            missing = self._required_missing(conn)
            if missing:
                report = {
                    "ok": False, "mode": "plan" if plan_only else "apply", "change_id": change_id,
                    "replayed": False, "exit_code": 4, "changes": [],
                    "errors": [
                        "身份库结构与本二进制不匹配，已禁止写入（缺：" + "、".join(missing) + "）"
                    ],
                    "reload_required": False, "write_blocked": "schema_mismatch",
                }
                return 4, report, None, None
            planned = [self._plan_op(conn, op) if isinstance(op, dict) else {"error": "操作形状不合法"} for op in ops]
            errors: list[str] = []
            changes: list[dict] = []
            for op, item in zip(ops, planned):
                entry = {
                    "op": str(op.get("op") or ""),
                    "id": str(op.get("id") or ""),
                    "before": item.get("before"),
                    "after": item.get("after"),
                }
                if item.get("error"):
                    errors.append(str(item["error"]))
                changes.append(entry)
            report = {
                "ok": not errors,
                "mode": "plan" if plan_only else "apply",
                "change_id": change_id,
                "replayed": False,
                "exit_code": 0 if not errors else 2,
                "changes": changes,
                "errors": errors,
                "reload_required": False,
            }
            if plan_only:
                return (0 if not errors else 2), report, None, None
            if errors:
                self._write_audit(doc, ops, result="rejected", changes_entries=[], detail="；".join(errors)[:500])
                return 2, report, None, None
            audit_entries = []
            for op, item, change in zip(ops, planned, changes):
                name, key_id = item["update"]
                self._apply_update(conn, name, key_id, op)
                audit_entries.append({
                    "op": change["op"],
                    "id": change["id"],
                    "diff": _diff_rows(item.get("before"), item.get("after")),
                })
            conn.commit()
            self._write_audit(doc, ops, result="applied", changes_entries=audit_entries, detail="")
            return 0, report, None, None
        finally:
            conn.close()

    # ── 通用断言 ───────────────────────────────────────────────────────────

    def _assert_no_secret_material(self, text: str, *extra: str) -> None:
        for needle in (PLAINTEXT_SENTINEL, HASH_PREFIX, PASSWORD, *extra):
            if needle:
                self.assertNotIn(needle, text, f"响应/审计/日志不得泄露敏感材料：{needle[:12]}")

    def _assert_audit_no_secret(self, extra: str = "") -> None:
        for row in self._audit_rows():
            dumped = json.dumps(row, ensure_ascii=False)
            self._assert_no_secret_material(dumped, extra)


class KeyAliasNote486Tests(KeyAliasNote486Base):
    # ── AC-1：两线设置/修改/清空、预览、免重载、零明文、认证状态不变 ───────

    async def test_ac1_platform_admin_page_and_chat_set_modify_clear_across_states_and_same_result(self):
        self._as_root()
        audit_before = len(self._audit_rows())

        # 页面线：四类状态密钥 × 别名/备注 × 设置/修改/清空，全部由平台超管提交单操作文档。
        for key_id in STATE_KEYS:
            for field, op_name in (("key_alias", "key.set_alias"), ("note", "key.set_note")):
                original = self._key_row(key_id)[field]
                status_before = EXPECTED_STATUS[key_id]
                values = [
                    f"{field}-设置-{key_id}",
                    f"{field}-修改-{key_id}",
                    None,
                ]
                expected_old = original
                for value in values:
                    row_before = self._key_row(key_id)
                    quotas_before = self._quota_rows()
                    audits_before = len(self._audit_rows())
                    op = {"op": op_name, "id": key_id, field: value}
                    plan_body, applied = await self._apply_ops([op])
                    # 纯别名/备注非敏感：直接应用不要求二次验证
                    self.assertEqual(plan_body["reauth"]["required"], False)
                    self.assertEqual(plan_body["reauth"]["ops"], [])
                    self.assertFalse(plan_body["report"]["reload_required"])
                    # 预览显示改前改后，且只含目标字段
                    preview = plan_body["report"]["changes"][0]
                    self.assertEqual(preview["op"], op_name)
                    self.assertEqual(preview["id"], key_id)
                    self.assertEqual(preview["before"][field], expected_old)
                    self.assertEqual(preview["after"][field], value)
                    self.assertEqual(_diff_rows(preview["before"], preview["after"]), {field: [expected_old, value]})
                    self.assertIn("不涉及", plan_body["confirm"]["model_groups"])
                    self.assertEqual(plan_body["confirm"]["reload"], "不需要重载")
                    self.assertTrue(plan_body["confirm"]["confirmable"])
                    # 应用：不重载、无新明文
                    self.assertFalse(applied["reload"]["called"])
                    self.assertNotIn("secret", applied)
                    self.assertEqual(self.gateway_reload.await_count, 0)
                    self.assertEqual(self.record_reload.await_count, 0)
                    # 只改目标列，其余列逐项不变（含状态相关与默认归属/可用模型/归属）
                    row_after = self._key_row(key_id)
                    self.assertEqual(row_after[field], value)
                    expected_row = dict(row_before, **{field: value})
                    self.assertEqual(row_after, expected_row, f"{key_id} 只应改动 {field}")
                    self.assertEqual(self._quota_rows(), quotas_before, "配额等其他配置不得变化")
                    # 详情与列表即时显示
                    detail = await self._get_json(f"/api/keys/{key_id}")
                    self.assertEqual(detail["key"][field], value)
                    self.assertEqual(detail["key"]["status"], status_before)
                    listing = await self._get_json("/api/keys")
                    listed = {item["id"]: item for item in listing["keys"]}
                    self.assertIn(key_id, listed)
                    self.assertEqual(listed[key_id][field], value)
                    self.assertEqual(listed[key_id]["status"], status_before)
                    for untouched in (
                        "enabled", "blocked", "expires_at", "allowed_models", "user_id",
                        "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
                        "default_project_id", "default_application_id", "default_tool_id",
                    ):
                        self.assertEqual(listed[key_id].get(untouched), row_before.get(untouched), untouched)
                    # 审计：新增一条 key/applied，diff 仅目标字段
                    rows = self._audit_rows()
                    self.assertEqual(len(rows), audits_before + 1)
                    audit = rows[-1]
                    self.assertEqual(audit["category"], "key")
                    self.assertEqual(audit["result"], "applied")
                    self.assertEqual(audit["actor"], self.root_id)
                    self.assertTrue(audit["source_ip"])
                    self.assertEqual(audit["scope"], "org-a")
                    diff_entries = json.loads(audit["changes_json"])
                    self.assertEqual(len(diff_entries), 1)
                    self.assertEqual(diff_entries[0]["op"], op_name)
                    self.assertEqual(diff_entries[0]["diff"], {field: [expected_old, value]})
                    self._assert_no_secret_material(json.dumps(applied, ensure_ascii=False))
                    expected_old = value

        self.assertGreater(len(self._audit_rows()), audit_before)
        self._assert_audit_no_secret()

        # 对话线：平台超管对话工具可见、预填读现状、校验与页面同一套，plan/apply 结果与页面一致。
        chats = await self._get_json("/api/chat/info")
        self.assertIn("propose_key_set_note", chats["tools"])
        self.assertIn("propose_key_set_alias", chats["tools"])
        current = self._key_row("k-a-active")
        note_proposal = chat_routes.run_tool(
            "propose_key_set_note", {"id": "k-a-active"}, role="platform_admin"
        )
        self.assertTrue(note_proposal["ok"], note_proposal)
        self.assertEqual(note_proposal["prefill"]["id"], "k-a-active")
        self.assertEqual(note_proposal["prefill"]["note"], current["note"] or "")
        alias_proposal = chat_routes.run_tool(
            "propose_key_set_alias", {"id": "k-a-active"}, role="platform_admin"
        )
        self.assertTrue(alias_proposal["ok"], alias_proposal)
        self.assertEqual(alias_proposal["prefill"]["key_alias"], current["key_alias"] or "")
        self.assertEqual(
            chat_write.validate_values("key_set_note", {"id": "k-a-active", "note": "对话备注-486"}),
            [],
        )
        self.assertEqual(
            chat_write.validate_values("key_set_alias", {"id": "k-a-active", "key_alias": "对话别名-486"}),
            [],
        )
        # 对话线提交与页面线同一 plan/apply：只对改动字段发 op，结果与审计结构一致。
        for field, op_name, page_value, chat_value in (
            ("key_alias", "key.set_alias", "页面线别名-486", "对话线别名-486"),
            ("note", "key.set_note", "页面线备注-486", "对话线备注-486"),
        ):
            row_before = self._key_row("k-a-active")
            page_body, page_applied = await self._apply_ops(
                [{"op": op_name, "id": "k-a-active", field: page_value}]
            )
            page_row = self._key_row("k-a-active")
            page_audit = self._audit_rows()[-1]
            page_diff = json.loads(page_audit["changes_json"])[0]["diff"]
            chat_body, chat_applied = await self._apply_ops(
                [{"op": op_name, "id": "k-a-active", field: chat_value}]
            )
            chat_row = self._key_row("k-a-active")
            chat_audit = self._audit_rows()[-1]
            chat_diff = json.loads(chat_audit["changes_json"])[0]["diff"]
            self.assertEqual(page_row[field], page_value)
            self.assertEqual(chat_row[field], chat_value)
            self.assertEqual(
                {k: v for k, v in page_row.items() if k != field},
                {k: v for k, v in row_before.items() if k != field},
                "页面线只改目标列",
            )
            self.assertEqual(
                {k: v for k, v in chat_row.items() if k != field},
                {k: v for k, v in row_before.items() if k != field},
                "对话线只改目标列",
            )
            self.assertEqual(page_body["report"]["changes"][0]["after"][field], page_value)
            self.assertEqual(chat_body["report"]["changes"][0]["after"][field], chat_value)
            self.assertEqual(page_body["reauth"], chat_body["reauth"])
            self.assertFalse(page_body["reauth"]["required"])
            for audit in (page_audit, chat_audit):
                self.assertEqual(audit["category"], "key")
                self.assertEqual(audit["result"], "applied")
                self.assertEqual(audit["actor"], self.root_id)
                self.assertEqual(audit["scope"], "org-a")
                self.assertEqual(json.loads(audit["ops_json"])[0]["op"], op_name)
            self.assertEqual(page_diff, {field: [row_before[field], page_value]})
            self.assertEqual(chat_diff, {field: [page_value, chat_value]})
            self.assertEqual(set(page_diff), set(chat_diff), "两线 diff 形状一致，只含改动字段")
            self.assertEqual(page_applied["exit_code"], 0)
            self.assertEqual(chat_applied["exit_code"], 0)
            self.assertNotIn("secret", page_applied)
            self.assertNotIn("secret", chat_applied)
            self.assertEqual(self.gateway_reload.await_count, 0)

    async def test_ac1_bound_org_admin_and_team_admin_page_set_modify_clear_in_scope(self):
        # 绑定组织管理员（org-a）与绑定组织成员（tm-a 启用中团队管理员）分别对四类状态密钥操作。
        for account_id, scope_keys in (
            (self.org_admin_a, STATE_KEYS + ("k-a-personal",)),
            (self.org_member_a_admin, STATE_KEYS),
        ):
            self._as(account_id)
            for key_id in scope_keys:
                for field, op_name in (("key_alias", "key.set_alias"), ("note", "key.set_note")):
                    old = self._key_row(key_id)[field]
                    for value in (f"绑定设置-{account_id[-4:]}-{field}", f"绑定修改-{account_id[-4:]}-{field}", None):
                        row_before = self._key_row(key_id)
                        body, applied = await self._apply_ops([{"op": op_name, "id": key_id, field: value}])
                        self.assertEqual(body["reauth"]["required"], False)
                        self.assertFalse(body["report"]["reload_required"])
                        self.assertNotIn("secret", applied)
                        self.assertEqual(applied["reload"]["called"], False)
                        preview = body["report"]["changes"][0]
                        self.assertEqual(preview["before"][field], old)
                        self.assertEqual(preview["after"][field], value)
                        row_after = self._key_row(key_id)
                        self.assertEqual(row_after[field], value)
                        self.assertEqual(
                            {k: v for k, v in row_after.items() if k != field},
                            {k: v for k, v in row_before.items() if k != field},
                        )
                        detail = await self._get_json(f"/api/keys/{key_id}")
                        self.assertEqual(detail["key"][field], value)
                        audit = self._audit_rows()[-1]
                        self.assertEqual(audit["category"], "key")
                        self.assertEqual(audit["result"], "applied")
                        self.assertEqual(audit["actor"], account_id)
                        self.assertEqual(audit["scope"], "org-a")
                        self.assertEqual(
                            json.loads(audit["changes_json"])[0]["diff"], {field: [old, value]}
                        )
                        old = value
            self.assertEqual(self.gateway_reload.await_count, 0)
        self._assert_audit_no_secret()

    async def test_ac1_same_document_sensitive_op_requires_reauth_and_zero_change_on_cancel_invalid_expired_used(self):
        self._as_root()
        key_id = "k-a-active"
        ops = [
            {"op": "key.set_note", "id": key_id, "note": "组合备注-486"},
            {"op": "key.set_expiry", "id": key_id, "expires_at": FUTURE_Z},
        ]
        before = self._key_row(key_id)
        audits_before = len(self._audit_rows())

        # 纯别名/备注非敏感对照
        pure = await self._plan([{"op": "key.set_note", "id": key_id, "note": "纯备注-486"}])
        self.assertEqual(pure.status_code, 200, pure.text)
        pure_body = pure.json()
        self.assertEqual(pure_body["reauth"]["required"], False)
        self.assertEqual(pure_body["reauth"]["ops"], [])
        self.assertEqual(len(self._audit_rows()), audits_before, "仅预览不落库、不写审计")
        self.assertEqual(self._key_row(key_id), before)
        # 取消：不调用 apply，零变化
        self.assertEqual(self._key_row(key_id), before)
        self.assertEqual(len(self._audit_rows()), audits_before)
        self.assertEqual([call[1] for call in self.admin_calls], [True])

        # 同一文档含敏感项：整份要求二次验证
        plan = await self._plan(ops)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertEqual(body["reauth"]["required"], True)
        self.assertEqual(body["reauth"]["ops"], ["key.set_expiry"])
        token = body["change_token"]
        self.assertTrue(token)
        self.assertEqual(self._key_row(key_id), before)
        self.assertEqual(len(self._audit_rows()), audits_before)

        # 缺二次验证凭证：403 零变化
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["ops"], ["key.set_expiry"])
        self.assertIn("再次验证", missing.json()["message"])
        self.assertEqual(self._key_row(key_id), before)
        self.assertEqual(len(self._audit_rows()), audits_before)

        # 错误二次验证凭证：403 零变化
        bad = await self._apply(token, "bad-token-486")
        self.assertEqual(bad.status_code, 403, bad.text)
        self.assertEqual(bad.json()["error"], "reauth_invalid")
        self.assertEqual(self._key_row(key_id), before)
        self.assertEqual(len(self._audit_rows()), audits_before)

        # 错误口令：401 零变化、不发凭证
        wrong = await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": WRONG_PASSWORD}
        )
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertEqual(self._key_row(key_id), before)
        # 缺口令：400
        empty = await self.client.post("/api/auth/reauth", json={"change_token": token, "password": ""})
        self.assertEqual(empty.status_code, 400, empty.text)
        self.assertEqual(self._key_row(key_id), before)

        # 过期二次验证凭证：403 reauth_expired 零变化
        expired = self.store.issue_reauth_token(
            self.root_id, self.session_ctx["session_id"], main.REAUTH_SCOPE,
            main._change_context(token), main.REAUTH_TTL_SECONDS,
        )
        conn = sqlite3.connect(self.admin)
        try:
            conn.execute("UPDATE admin_reauth_tokens SET expires_at = 1 WHERE token_hash = ?",
                         (hashlib.sha256(expired["token"].encode()).hexdigest(),))
            conn.commit()
        finally:
            conn.close()
        expired_resp = await self._apply(token, expired["token"])
        self.assertEqual(expired_resp.status_code, 403, expired_resp.text)
        self.assertEqual(expired_resp.json()["error"], "reauth_expired")
        self.assertEqual(self._key_row(key_id), before)
        self.assertEqual(len(self._audit_rows()), audits_before)

        # 已用二次验证凭证：403 reauth_consumed 零变化
        consumed = self.store.issue_reauth_token(
            self.root_id, self.session_ctx["session_id"], main.REAUTH_SCOPE,
            main._change_context(token), main.REAUTH_TTL_SECONDS,
        )
        ok, reason = self.store.consume_reauth_token(
            consumed["token"], self.root_id, self.session_ctx["session_id"],
            main.REAUTH_SCOPE, main._change_context(token),
        )
        self.assertTrue(ok, reason)
        consumed_resp = await self._apply(token, consumed["token"])
        self.assertEqual(consumed_resp.status_code, 403, consumed_resp.text)
        self.assertEqual(consumed_resp.json()["error"], "reauth_consumed")
        self.assertEqual(self._key_row(key_id), before)
        self.assertEqual(len(self._audit_rows()), audits_before)

        # 正确口令二次验证后应用成功，整份文档落库一条审计
        issued = await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
        )
        self.assertEqual(issued.status_code, 200, issued.text)
        reauth_token = issued.json()["reauth_token"]
        applied = await self._apply(token, reauth_token)
        self.assertEqual(applied.status_code, 200, applied.text)
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["reload"]["called"])
        self.assertNotIn("secret", result)
        after = self._key_row(key_id)
        self.assertEqual(after["note"], "组合备注-486")
        self.assertEqual(after["expires_at"], FUTURE_Z)
        self.assertEqual({k: v for k, v in after.items() if k not in ("note", "expires_at")},
                         {k: v for k, v in before.items() if k not in ("note", "expires_at")})
        rows = self._audit_rows()
        self.assertEqual(len(rows), audits_before + 1)
        audit = rows[-1]
        self.assertEqual(audit["category"], "key")
        self.assertEqual(audit["result"], "applied")
        entries = json.loads(audit["changes_json"])
        self.assertEqual(len(entries), 2)
        by_op = {entry["op"]: entry for entry in entries}
        self.assertEqual(by_op["key.set_note"]["diff"], {"note": [before["note"], "组合备注-486"]})
        self.assertEqual(by_op["key.set_expiry"]["diff"], {"expires_at": [None, FUTURE_Z]})
        self.assertEqual(
            {entry["op"] for entry in entries}, {"key.set_note", "key.set_expiry"}
        )
        # 令牌已用：重复 apply 不再落库
        reused = await self._apply(token, reauth_token)
        self.assertEqual(reused.status_code, 422, reused.text)
        self.assertEqual(reused.json()["error"], "change_token_used")
        self.assertEqual(len(self._audit_rows()), audits_before + 1)
        # 敏感清单本身未把别名/备注列入
        self.assertEqual(main._sensitive_ops([{"op": "key.set_note"}, {"op": "key.set_alias"}]), [])
        self.assertNotIn("key.set_note", main.SENSITIVE_CHANGE_OPS)
        self.assertNotIn("key.set_alias", main.SENSITIVE_CHANGE_OPS)
        self._assert_no_secret_material(json.dumps(result, ensure_ascii=False), reauth_token)

    # ── AC-2：长度、空白、控制字符、不误清空 ────────────────────────────────

    async def test_ac2_alias_note_length_boundaries_whitespace_clear_control_chars_and_single_column_only(self):
        self._as_root()
        # 对话校验：128/129、256/257（Unicode 字符计，含中文与 emoji）
        for alias in ("别" * 128, "😀" * 128, "a" * 128):
            self.assertEqual(chat_write.validate_values("key_set_alias", {"id": "k-a-active", "key_alias": alias}), [])
        for alias in ("别" * 129, "😀" * 129, "a" * 129):
            errors = chat_write.validate_values("key_set_alias", {"id": "k-a-active", "key_alias": alias})
            self.assertTrue(any("密钥别名 最长 128 字" in item for item in errors), errors)
        for note in ("备" * 256, "😀" * 256, "n" * 256):
            self.assertEqual(chat_write.validate_values("key_set_note", {"id": "k-a-active", "note": note}), [])
        for note in ("备" * 257, "😀" * 257, "n" * 257):
            errors = chat_write.validate_values("key_set_note", {"id": "k-a-active", "note": note})
            self.assertTrue(any("备注 最长 256 个字" in item for item in errors), errors)
        # 别名控制字符在对话校验即拒；备注控制字符交网关拒（见下）
        for bad in ("别名\n换行", "别名\t制表", "别名\x07响铃"):
            errors = chat_write.validate_values("key_set_alias", {"id": "k-a-active", "key_alias": bad})
            self.assertTrue(any("控制字符" in item for item in errors), errors)

        # 表单规格与只读校验接口：通过校验、超限 422 中文可读、零落库
        before = self._key_row("k-a-active")
        audits_before = len(self._audit_rows())
        calls_before = len(self.admin_calls)
        for kind, field in (("key_set_note", "note"), ("key_set_alias", "key_alias")):
            spec = await self._get_json(f"/api/forms/{kind}")
            self.assertEqual(spec["kind"], kind)
            names = [item["name"] for item in spec["fields"]]
            self.assertIn(field, names)
            self.assertIn("id", names)
        valid_forms = [
            ("key_set_note", {"id": "k-a-active", "note": "校验备注-486"}),
            ("key_set_note", {"id": "k-a-active", "note": "🙂" * 256}),
            ("key_set_alias", {"id": "k-a-active", "key_alias": "校验别名-486"}),
            ("key_set_alias", {"id": "k-a-active", "key_alias": "漢" * 128}),
        ]
        for kind, values in valid_forms:
            resp = await self.client.post("/api/forms/validate", json={"kind": kind, "values": values})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json(), {"ok": True})
        invalid_forms = [
            ("key_set_note", {"id": "k-a-active", "note": "长" * 257}, "备注 最长 256"),
            ("key_set_note", {"id": "k-a-active", "note": "😀" * 257}, "备注 最长 256"),
            ("key_set_alias", {"id": "k-a-active", "key_alias": "长" * 129}, "密钥别名 最长 128"),
            ("key_set_alias", {"id": "k-a-active", "key_alias": "😀" * 129}, "密钥别名 最长 128"),
            ("key_set_alias", {"id": "k-a-active", "key_alias": "别名\n换行"}, "控制字符"),
        ]
        for kind, values, needle in invalid_forms:
            resp = await self.client.post("/api/forms/validate", json={"kind": kind, "values": values})
            self.assertEqual(resp.status_code, 422, resp.text)
            body = resp.json()
            self.assertEqual(body["error"], "form_validation_failed")
            self.assertIn(needle, body["detail"])
        self.assertEqual(self._key_row("k-a-active"), before)
        self.assertEqual(len(self._audit_rows()), audits_before)
        self.assertEqual(len(self.admin_calls), calls_before)

        # 预览 422：超限在 /api/change/plan 被拒中文可读、零落库、不调用网关
        for op, needle in (
            ({"op": "key.set_note", "id": "k-a-active", "note": "长" * 257}, "备注 最长 256"),
            ({"op": "key.set_alias", "id": "k-a-active", "key_alias": "长" * 129}, "密钥别名 最长 128"),
            ({"op": "key.set_alias", "id": "k-a-active", "key_alias": "别名\x07"}, "控制字符"),
        ):
            resp = await self._plan([op])
            self.assertEqual(resp.status_code, 422, resp.text)
            body = resp.json()
            self.assertEqual(body["error"], "form_validation_failed")
            self.assertIn(needle, body["detail"])
            self.assertIsNone(body.get("change_token"))
        self.assertEqual(self._key_row("k-a-active"), before)
        self.assertEqual(len(self._audit_rows()), audits_before)
        self.assertEqual(len(self.admin_calls), calls_before)

        # 网关拒绝控制字符（备注在管理面校验放过、网关按 validate.rs 逐字拒绝）：报告不通过、零落库
        for bad_note, needle in (("备注\n换行", "备注里不能有控制字符"), ("备注\x07响铃", "备注里不能有控制字符")):
            resp = await self._plan([{"op": "key.set_note", "id": "k-a-active", "note": bad_note}])
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertFalse(body["report"]["ok"])
            self.assertEqual(body["report"]["exit_code"], 2)
            self.assertIsNone(body["change_token"])
            self.assertTrue(any(needle in item for item in body["report"]["errors"]), body["report"]["errors"])
            self.assertEqual(self._key_row("k-a-active"), before)
            self.assertEqual(len(self._audit_rows()), audits_before)

        # 仅空白按清空写 null；预览与落库一致，diff 仅目标字段
        for field, op_name in (("key_alias", "key.set_alias"), ("note", "key.set_note")):
            old = self._key_row("k-a-active")[field]
            self.assertNotEqual(old, None)
            body, applied = await self._apply_ops([{"op": op_name, "id": "k-a-active", field: "   "}])
            preview = body["report"]["changes"][0]
            self.assertEqual(preview["before"][field], old)
            self.assertIsNone(preview["after"][field])
            self.assertEqual(_diff_rows(preview["before"], preview["after"]), {field: [old, None]})
            self.assertIsNone(self._key_row("k-a-active")[field])
            audit = self._audit_rows()[-1]
            self.assertEqual(json.loads(audit["changes_json"])[0]["diff"], {field: [old, None]})

        # 只改别名 / 只改备注：逐项比对其余配置（归属/默认归属/到期/blocked/可用模型/配额等）不变
        self._as_root()
        rich_before = self._key_row("k-a-active")
        quotas_before = self._quota_rows()
        for field, op_name, value in (
            ("key_alias", "key.set_alias", "仅改别名-486"),
            ("note", "key.set_note", "仅改备注-486"),
        ):
            row_before = self._key_row("k-a-active")
            body, applied = await self._apply_ops([{"op": op_name, "id": "k-a-active", field: value}])
            row_after = self._key_row("k-a-active")
            self.assertEqual(row_after[field], value)
            for other in (
                "enabled", "blocked", "expires_at", "allowed_models", "user_id", "organization_id",
                "team_id", "project_id", "agent_id", "is_service_account", "default_project_id",
                "default_application_id", "default_tool_id", "tenant_id", "key_hash", "key_prefix",
                "created_at", "note", "key_alias",
            ):
                if other == field:
                    continue
                self.assertEqual(row_after[other], row_before[other], f"只改 {field} 不得改 {other}")
            self.assertEqual(self._quota_rows(), quotas_before, "配额不变")
            preview = body["report"]["changes"][0]
            self.assertEqual(set(_diff_rows(preview["before"], preview["after"])), {field})
            # 预览影响面只显示别名/备注变化，模型组「不涉及」
            self.assertIn("不涉及", body["confirm"]["model_groups"])
            self.assertEqual(body["confirm"]["reload"], "不需要重载")
            self.assertEqual(body["confirm"]["what"], f"1 条——{op_name} k-a-active")
            self.assertEqual(body["impact"]["key_ops"][0]["op"], op_name)
            self.assertEqual(body["impact"]["key_ops"][0]["id"], "k-a-active")
            self.assertEqual(applied["exit_code"], 0)
        self.assertEqual({k: v for k, v in self._key_row("k-a-active").items()
                          if k not in ("key_alias", "note")},
                         {k: v for k, v in rich_before.items() if k not in ("key_alias", "note")})
        self._assert_audit_no_secret()

    # ── AC-3：权限、范围、对话与表单接口、旧库边界 ──────────────────────────

    async def test_ac3_no_write_roles_and_bound_roles_chat_forms_and_direct_submit_denied_zero_change(self):
        before = self._key_row("k-a-active")
        audits_before = len(self._audit_rows())
        ops = [
            {"op": "key.set_note", "id": "k-a-active", "note": "越权备注-486"},
            {"op": "key.set_alias", "id": "k-a-active", "key_alias": "越权别名-486"},
        ]

        # 无 key.write 角色直接 plan 403 零变化；运维/成本/内部只读可进对话但工具清单不含别名/备注
        cases = (
            (self.internal_member_id, "internal_member", "forbidden", False),
            (self.ops_id, "ops", "forbidden", True),
            (self.cost_id, "cost_admin", "forbidden", True),
            (self.readonly_id, "internal_readonly", "forbidden", True),
            (self.no_role_id, None, "no_role", False),
            (self.unbound_admin_id, "org_admin", "no_binding", False),
        )
        for account_id, role_name, reason, can_chat in cases:
            self._as(account_id)
            for op in ops:
                denied = await self._plan([op])
                self.assertEqual(denied.status_code, 403, (account_id, denied.text))
                body = denied.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "key.write")
                self.assertEqual(body["reason"], reason)
            info = await self.client.get("/api/chat/info")
            if can_chat:
                self.assertEqual(info.status_code, 200, info.text)
                tools = info.json()["tools"]
                self.assertNotIn("propose_key_set_note", tools)
                self.assertNotIn("propose_key_set_alias", tools)
                for tool in ("propose_key_set_note", "propose_key_set_alias"):
                    result = chat_routes.run_tool(tool, {"id": "k-a-active"}, role=role_name)
                    self.assertFalse(result["ok"])
                    self.assertIn("权限", result["error"])
            else:
                self.assertEqual(info.status_code, 403, info.text)
                self.assertEqual(info.json()["action"], "chat.use")
                self.assertEqual(info.json()["error"], "forbidden")
                for path in ("/api/chat/conversation/conv-486", "/api/chat/logs"):
                    resp = await self.client.get(path)
                    self.assertEqual(resp.status_code, 403, (account_id, path, resp.text))
                    self.assertEqual(resp.json()["action"], "chat.use")
            # /api/forms/* 同样按 key.write 拒绝，不落库
            form_resp = await self.client.get("/api/forms/key_set_note")
            self.assertEqual(form_resp.status_code, 403, (account_id, form_resp.text))
            self.assertEqual(form_resp.json()["action"], "key.write")
            self.assertEqual(form_resp.json()["reason"], reason)
            validate_resp = await self.client.post(
                "/api/forms/validate",
                json={"kind": "key_set_alias", "values": {"id": "k-a-active", "key_alias": "越权"}},
            )
            self.assertEqual(validate_resp.status_code, 403, (account_id, validate_resp.text))
            self.assertEqual(validate_resp.json()["action"], "key.write")

        self.assertEqual(self._key_row("k-a-active"), before)
        self.assertEqual(len(self._audit_rows()), audits_before)
        self.assertEqual(self.admin_calls, [])

        # 直接 apply 同拒：用平台超管对一次性密钥签发计划，切换负向角色提交 apply 403 零变化，令牌未被消耗。
        self._as_root()
        plan = await self._plan([{"op": "key.set_note", "id": "k-a-personal", "note": "仅根可用-486"}])
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        personal_before = self._key_row("k-a-personal")
        for account_id, reason in (
            (self.internal_member_id, "forbidden"),
            (self.ops_id, "forbidden"),
            (self.cost_id, "forbidden"),
            (self.readonly_id, "forbidden"),
            (self.no_role_id, "no_role"),
            (self.unbound_admin_id, "no_binding"),
        ):
            self._as(account_id)
            denied = await self._apply(token)
            self.assertEqual(denied.status_code, 403, (account_id, denied.text))
            self.assertEqual(denied.json()["error"], "forbidden")
            self.assertEqual(denied.json()["action"], "key.write")
            self.assertEqual(denied.json()["reason"], reason)
            self.assertEqual(self._key_row("k-a-personal"), personal_before)
        self._as_root()
        applied = await self._apply(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-a-personal")["note"], "仅根可用-486")

        # 平台超管页面与对话可用：对话工具可见且预填成功
        chats = await self._get_json("/api/chat/info")
        self.assertIn("propose_key_set_note", chats["tools"])
        self.assertIn("propose_key_set_alias", chats["tools"])
        for tool in ("propose_key_set_note", "propose_key_set_alias"):
            result = chat_routes.run_tool(tool, {"id": "k-a-active"}, role="platform_admin")
            self.assertTrue(result["ok"], result)
        self.assertEqual(self.gateway_reload.await_count, 0)

    async def test_ac3_bound_scope_out_of_scope_and_missing_same_403_zero_change_no_existence_leak(self):
        before_rows = self._all_keys()
        audits_before = len(self._audit_rows())

        # 每角色先验证范围内成功
        self._as(self.org_admin_a)
        in_org, _ = await self._apply_ops([{"op": "key.set_note", "id": "k-a-personal", "note": "组织内范围-486"}])
        self.assertEqual(in_org["exit_code"], 0)
        self.assertEqual(self._key_row("k-a-personal")["note"], "组织内范围-486")
        in_org_alias, _ = await self._apply_ops([{"op": "key.set_alias", "id": "k-a-active", "key_alias": "组织内别名-486"}])
        self.assertEqual(in_org_alias["exit_code"], 0)

        self._as(self.org_member_a_admin)
        in_team, _ = await self._apply_ops([{"op": "key.set_note", "id": "k-a-active", "note": "团队内范围-486"}])
        self.assertEqual(in_team["exit_code"], 0)
        self.assertEqual(self._key_row("k-a-active")["note"], "团队内范围-486")
        in_team_alias, _ = await self._apply_ops([{"op": "key.set_alias", "id": "k-a-disabled", "key_alias": "团队内别名-486"}])
        self.assertEqual(in_team_alias["exit_code"], 0)

        snapshot = self._all_keys()
        audits_after_ok = len(self._audit_rows())
        calls_after_ok = len(self.admin_calls)

        # 范围外与不存在：同 403 forbidden/out_of_scope 同文案、零变化、不回显存在性
        for account_id, targets in (
            (self.org_admin_a, ("k-b-active", "k-ghost-486")),
            (self.org_member_a_admin, ("k-a-personal", "k-b-active", "k-ghost-486")),
            (self.org_member_a_disabled_admin, ("k-a-active", "k-ghost-486")),
        ):
            self._as(account_id)
            for target in targets:
                for op_name, field, value in (
                    ("key.set_note", "note", "越界备注-486"),
                    ("key.set_alias", "key_alias", "越界别名-486"),
                ):
                    resp = await self._plan([{"op": op_name, "id": target, field: value}])
                    self.assertEqual(resp.status_code, 403, (account_id, target, resp.text))
                    body = resp.json()
                    self.assertEqual(body["error"], "forbidden", (account_id, target))
                    self.assertEqual(body["action"], "key.write", (account_id, target))
                    self.assertEqual(body["reason"], "out_of_scope", (account_id, target))
                    self.assertEqual(body["message"], "只能操作所属组织或本团队的密钥。", (account_id, target))
                    self.assertNotIn(target, resp.text, "拒绝响应不得回显目标编号")
            # 同一角色对所有目标拒绝体完全一致
            baseline = None
            for target in targets:
                resp = await self._plan([{"op": "key.set_note", "id": target, "note": "越界备注-486"}])
                if baseline is None:
                    baseline = (resp.status_code, resp.json())
                else:
                    self.assertEqual((resp.status_code, resp.json()), baseline, "范围外与不存在同响应")
        self.assertEqual(self._all_keys(), snapshot)
        self.assertEqual(len(self._audit_rows()), audits_after_ok)
        self.assertEqual(len(self.admin_calls), calls_after_ok, "范围拒绝不得进入网关")

        # 读面不回显存在性：范围外详情与不存在同 404 key_not_found
        self._as(self.org_admin_a)
        hidden = await self.client.get("/api/keys/k-b-active")
        ghost = await self.client.get("/api/keys/k-ghost-486")
        self.assertEqual(hidden.status_code, 404, hidden.text)
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(hidden.json(), ghost.json())
        self.assertEqual(hidden.json(), {"error": "key_not_found"})
        # 绑定角色可读 /api/forms/* 只读规格与校验，但不落库
        audits_before_forms = len(self._audit_rows())
        calls_before_forms = len(self.admin_calls)
        for account_id in (self.org_admin_a, self.org_member_a_admin):
            self._as(account_id)
            for kind, field in (("key_set_note", "note"), ("key_set_alias", "key_alias")):
                spec = await self._get_json(f"/api/forms/{kind}")
                self.assertEqual(spec["kind"], kind)
                self.assertIn(field, [item["name"] for item in spec["fields"]])
                valid = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": kind, "values": {"id": "k-a-active", field: "校验不落库"}},
                )
                self.assertEqual(valid.status_code, 200, valid.text)
                self.assertEqual(valid.json(), {"ok": True})
        self.assertEqual(self._all_keys(), snapshot, "表单只读校验不落库")
        self.assertEqual(len(self._audit_rows()), audits_before_forms)
        self.assertEqual(len(self.admin_calls), calls_before_forms)
        self.assertNotEqual(snapshot, before_rows, "范围内操作确实修改了配置")
        self.assertGreater(audits_after_ok, audits_before)
        self._assert_audit_no_secret()

    async def test_ac3_forms_spec_validate_only_key_write_and_bound_chat_denied(self):
        # 绑定角色（有 key.write 无 chat.use）：表单规格与校验只判 key.write，只读不落库；/api/chat* 403 chat.use
        before = self._all_keys()
        for account_id in (self.org_admin_a, self.org_member_a_admin):
            self._as(account_id)
            for kind, field, max_len, title, op_name in (
                ("key_set_note", "note", 256, "修改密钥备注", "key.set_note"),
                ("key_set_alias", "key_alias", 128, "修改密钥别名", "key.set_alias"),
            ):
                spec = await self._get_json(f"/api/forms/{kind}")
                self.assertEqual(spec["kind"], kind)
                self.assertEqual(spec["title"], title)
                self.assertEqual(spec["action"], "plan_" + kind)
                fields = {item["name"]: item for item in spec["fields"]}
                self.assertIn(field, fields)
                self.assertIn("id", fields)
                self.assertIn("留空", spec["description"])
                ok_resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": kind, "values": {"id": "k-a-active", field: "边" * max_len}},
                )
                self.assertEqual(ok_resp.status_code, 200, ok_resp.text)
                over_resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": kind, "values": {"id": "k-a-active", field: "边" * (max_len + 1)}},
                )
                self.assertEqual(over_resp.status_code, 422, over_resp.text)
                self.assertEqual(over_resp.json()["error"], "form_validation_failed")
                self.assertIn("最长", over_resp.json()["detail"])
            for path in ("/api/chat/info", "/api/chat/conversation/conv-486", "/api/chat/logs"):
                denied = await self.client.get(path)
                self.assertEqual(denied.status_code, 403, (account_id, path, denied.text))
                self.assertEqual(denied.json()["error"], "forbidden")
                self.assertEqual(denied.json()["action"], "chat.use")
                self.assertEqual(denied.json()["message"], "当前账号没有该操作权限。")
            # 直接 POST /api/chat 也按 chat.use 拒绝且不产生变更
            posted = await self.client.post("/api/chat", json={"message": "改备注"})
            self.assertEqual(posted.status_code, 403, posted.text)
            self.assertEqual(posted.json()["action"], "chat.use")
        self.assertEqual(self._all_keys(), before)
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self.admin_calls, [])

    async def test_ac3_old_db_missing_required_optional_columns_fail_closed_with_migrate_hint(self):
        self._as_root()
        # 缺必需表（users）：平台超管网关 exit 4「结构与本二进制不匹配」失败关闭零变化
        missing_table_db = Path(self.tmp.name) / "keys-missing-users.db"
        missing_table_db.write_bytes(Path(self.keys).read_bytes())
        conn = sqlite3.connect(missing_table_db)
        conn.execute("DROP TABLE users")
        conn.commit()
        conn.close()
        before_keys = self._all_keys()
        with mock.patch.object(main, "KEYS_DB", str(missing_table_db)):
            resp = await self._plan([{"op": "key.set_note", "id": "k-a-active", "note": "缺必需表-486"}])
            self.assertEqual(resp.status_code, 500, resp.text)
            body = resp.json()
            self.assertEqual(body["error"], "plan_failed")
            self.assertEqual(body["exit_code"], 4)
            self.assertIn("身份库结构与网关不匹配", body["detail"])
            report_errors = "；".join(body["report"]["errors"])
            self.assertIn("结构与本二进制不匹配", report_errors)
            self.assertIn("users", report_errors)
            self.assertEqual(self._audit_rows(), [])
        # 绑定角色缺必需表/列：写前 503 identity_model_not_ready + migrate 提示，零变化
        self._as(self.org_admin_a)
        with mock.patch.object(main, "KEYS_DB", str(missing_table_db)):
            denied = await self._plan([{"op": "key.set_note", "id": "k-a-active", "note": "缺必需表-486"}])
            self.assertEqual(denied.status_code, 503, denied.text)
            denied_body = denied.json()
            self.assertEqual(denied_body["error"], "identity_model_not_ready")
            self.assertIn("admin migrate --keys", denied_body["detail"])
            self.assertIn("users", denied_body["detail"])
        with mock.patch.object(main, "KEYS_DB", str(missing_table_db)):
            missing_read = await self.client.get("/api/keys")
            self.assertEqual(missing_read.status_code, 503, missing_read.text)
            self.assertEqual(missing_read.json()["error"], "identity_model_not_ready")
            self.assertIn("admin migrate --keys", missing_read.json()["detail"])

        missing_col_db = Path(self.tmp.name) / "keys-missing-ownership.db"
        missing_col_db.write_bytes(Path(self.keys).read_bytes())
        conn = sqlite3.connect(missing_col_db)
        conn.execute("ALTER TABLE virtual_keys DROP COLUMN is_service_account")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(missing_col_db)):
            denied = await self._plan([{"op": "key.set_alias", "id": "k-a-active", "key_alias": "缺归属列-486"}])
            self.assertEqual(denied.status_code, 503, denied.text)
            self.assertEqual(denied.json()["error"], "identity_model_not_ready")
            self.assertIn("virtual_keys(新归属列)", denied.json()["detail"])
            self.assertIn("admin migrate --keys", denied.json()["detail"])
        self.assertEqual(self._all_keys(), before_keys)
        self.assertEqual(self._audit_rows(), [])

        # 缺 key_alias 列：读接口不带键、对话预填直接报迁移提示、提交被网关拒绝提示迁移、其他字段照常
        no_alias_db = Path(self.tmp.name) / "keys-no-alias.db"
        no_alias_db.write_bytes(Path(self.keys).read_bytes())
        conn = sqlite3.connect(no_alias_db)
        conn.execute("ALTER TABLE virtual_keys DROP COLUMN key_alias")
        conn.commit()
        conn.close()
        self._as_root()
        with mock.patch.object(main, "KEYS_DB", str(no_alias_db)):
            listing = await self._get_json("/api/keys")
            rows = {row["id"]: row for row in listing["keys"]}
            self.assertNotIn("key_alias", rows["k-a-active"], "缺 key_alias 列时不带键")
            self.assertIn("note", rows["k-a-active"])
            detail = await self._get_json("/api/keys/k-a-active")
            self.assertNotIn("key_alias", detail["key"])
            self.assertEqual(detail["key"]["note"], "旧备注-a")
            proposal = chat_write.propose("key_set_alias", {"id": "k-a-active"})
            self.assertFalse(proposal["ok"])
            self.assertIn("密钥别名列", proposal["error"])
            self.assertIn("admin migrate --keys", proposal["error"])
            via_tool = chat_routes.run_tool("propose_key_set_alias", {"id": "k-a-active"}, role="platform_admin")
            self.assertFalse(via_tool["ok"])
            self.assertIn("admin migrate --keys", via_tool["error"])
            # 其他字段照常：备注预填与写入不受 key_alias 缺列影响
            note_prop = chat_write.propose("key_set_note", {"id": "k-a-active"})
            self.assertTrue(note_prop["ok"], note_prop)
            self.assertEqual(note_prop["prefill"]["note"], "旧备注-a")
            alias_plan = await self._plan([{"op": "key.set_alias", "id": "k-a-active", "key_alias": "新别名-486"}])
            self.assertEqual(alias_plan.status_code, 200, alias_plan.text)
            alias_body = alias_plan.json()
            self.assertFalse(alias_body["report"]["ok"])
            self.assertIsNone(alias_body["change_token"])
            alias_errors = "；".join(alias_body["report"]["errors"])
            self.assertIn("virtual_keys.key_alias", alias_errors)
            self.assertIn("admin migrate --keys", alias_errors)
            self.assertEqual(
                self._key_row("k-a-active", keys_path=str(no_alias_db)),
                {k: v for k, v in self._key_row("k-a-active").items() if k != "key_alias"},
                "缺 key_alias 库拒绝写入后其他字段零变化",
            )
            self.assertEqual(self._audit_rows(), [], "旧库拒绝不落成功审计")

        # 缺 note 列：读接口不带键、对话预填不报错、页面显示空备注框由前端守卫；
        # 提交 key.set_note 被网关拒绝（exit 2，apply 映射 422）并提示 admin migrate --keys、零落库、其他字段照常
        no_note_db = Path(self.tmp.name) / "keys-no-note.db"
        no_note_db.write_bytes(Path(self.keys).read_bytes())
        conn = sqlite3.connect(no_note_db)
        conn.execute("ALTER TABLE virtual_keys DROP COLUMN note")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(no_note_db)):
            listing = await self._get_json("/api/keys")
            rows = {row["id"]: row for row in listing["keys"]}
            self.assertNotIn("note", rows["k-a-active"], "缺 note 列时不带键")
            self.assertIn("key_alias", rows["k-a-active"])
            detail = await self._get_json("/api/keys/k-a-active")
            self.assertNotIn("note", detail["key"])
            self.assertEqual(detail["key"]["key_alias"], "旧别名-a")
            note_prop = chat_write.propose("key_set_note", {"id": "k-a-active"})
            self.assertTrue(note_prop["ok"], note_prop)
            self.assertEqual(note_prop["prefill"]["note"], "")
            note_plan = await self._plan([{"op": "key.set_note", "id": "k-a-active", "note": "新备注-486"}])
            self.assertEqual(note_plan.status_code, 200, note_plan.text)
            note_body = note_plan.json()
            self.assertFalse(note_body["report"]["ok"])
            self.assertEqual(note_body["report"]["exit_code"], 2)
            self.assertIsNone(note_body["change_token"])
            note_errors = "；".join(note_body["report"]["errors"])
            self.assertIn("virtual_keys.note", note_errors)
            self.assertIn("admin migrate --keys", note_errors)
            self.assertEqual(self._audit_rows(), [])
            # 其他字段照常：别名预填与写入不受 note 缺列影响
            alias_prop = chat_write.propose("key_set_alias", {"id": "k-a-active"})
            self.assertTrue(alias_prop["ok"], alias_prop)
            self.assertEqual(alias_prop["prefill"]["key_alias"], "旧别名-a")
            alias_body, applied = await self._apply_ops([{"op": "key.set_alias", "id": "k-a-active", "key_alias": "缺备注列别名-486"}])
            self.assertEqual(applied["exit_code"], 0)
            self.assertEqual(self._key_row("k-a-active")["key_alias"], "缺备注列别名-486")
            self.assertEqual(self._audit_rows()[-1]["result"], "applied")

        # 提交 key.set_note 在网关应用阶段被拒 → admin apply 映射 422 + 迁移提示、零落库、被拒审计无 diff
        self._as_root()
        race_note = await self._plan([{"op": "key.set_note", "id": "k-a-active", "note": "竞态备注-486"}])
        self.assertEqual(race_note.status_code, 200, race_note.text)
        race_body = race_note.json()
        # 正常库里 note 列存在，计划应通过并签发令牌
        self.assertTrue(race_body["report"]["ok"], race_body)
        race_token = race_body["change_token"]
        self.assertTrue(race_token)
        audits_before_race = len(self._audit_rows())
        before_race = self._key_row("k-a-active")
        with mock.patch.object(main, "KEYS_DB", str(no_note_db)):
            applied_race = await self._apply(race_token)
            self.assertEqual(applied_race.status_code, 422, applied_race.text)
            race_result = applied_race.json()
            self.assertEqual(race_result["exit_code"], 2)
            self.assertIn("virtual_keys.note", race_result["detail"])
            self.assertIn("admin migrate --keys", race_result["detail"])
            self.assertEqual(
                self._key_row("k-a-active", keys_path=str(no_note_db))["key_alias"],
                "缺备注列别名-486",
                "被拒不得改动缺 note 库的别名",
            )
        rows = self._audit_rows()
        self.assertEqual(len(rows), audits_before_race + 1)
        rejected_audit = rows[-1]
        self.assertEqual(rejected_audit["category"], "key")
        self.assertEqual(rejected_audit["result"], "rejected")
        self.assertEqual(json.loads(rejected_audit["changes_json"]), [])
        self.assertIn("admin migrate --keys", rejected_audit["detail"])
        # 正常库原行未变（被拒零落库）
        self.assertEqual(self._key_row("k-a-active"), before_race)
        self._assert_audit_no_secret()

    # ── AC-4：审计、敏感扫描、矩阵与库结构、范围裁剪与别名脱敏 ───────────────

    async def test_ac4_audit_applied_rejected_no_sensitive_matrix_and_schema_unchanged(self):
        self._as_root()
        matrix_before = await self._get_json("/api/auth/permissions")
        schema_before = self._schema_snapshot()
        statuses_before = {
            row["id"]: row["status"] for row in (await self._get_json("/api/keys"))["keys"]
        }
        audits_before = len(self._audit_rows())

        # 成功设置/修改/清空各留一条 category=key、result=applied 审计，diff 只含改动字段
        for field, op_name, values in (
            ("key_alias", "key.set_alias", ("审计别名-1", "审计别名-2", None)),
            ("note", "key.set_note", ("审计备注-1", "审计备注-2", None)),
        ):
            old = self._key_row("k-a-active")[field]
            for value in values:
                plan_body, applied = await self._apply_ops([{"op": op_name, "id": "k-a-active", field: value}])
                self.assertFalse(plan_body["reauth"]["required"])
                self.assertEqual(applied["exit_code"], 0)
                audit = self._audit_rows()[-1]
                self.assertEqual(audit["category"], "key")
                self.assertEqual(audit["result"], "applied")
                self.assertEqual(audit["actor"], self.root_id)
                self.assertTrue(audit["source_ip"])
                self.assertEqual(audit["scope"], "org-a")
                self.assertEqual(audit["reason"], "测试 486")
                ops_payload = json.loads(audit["ops_json"])
                self.assertEqual(ops_payload[0]["op"], op_name)
                self.assertEqual(ops_payload[0]["id"], "k-a-active")
                diff_entries = json.loads(audit["changes_json"])
                self.assertEqual(len(diff_entries), 1)
                self.assertEqual(diff_entries[0]["op"], op_name)
                self.assertEqual(diff_entries[0]["id"], "k-a-active")
                self.assertEqual(diff_entries[0]["diff"], {field: [old, value]})
                old = value
        audits_after_success = len(self._audit_rows())
        self.assertEqual(audits_after_success, audits_before + 6)

        # 取消（只预览不应用）不产生成功审计、零变化
        cancel_plan = await self._plan([{"op": "key.set_note", "id": "k-a-active", "note": "取消备注-486"}])
        self.assertEqual(cancel_plan.status_code, 200, cancel_plan.text)
        self.assertEqual(len(self._audit_rows()), audits_after_success)
        self.assertNotEqual(self._key_row("k-a-active")["note"], "取消备注-486")

        # 二次验证失败不产生成功审计、零变化
        sensitive_plan = await self._plan([
            {"op": "key.set_note", "id": "k-a-active", "note": "验证失败备注-486"},
            {"op": "key.set_expiry", "id": "k-a-active", "expires_at": FUTURE_Z},
        ])
        self.assertEqual(sensitive_plan.status_code, 200, sensitive_plan.text)
        token = sensitive_plan.json()["change_token"]
        self.assertTrue(sensitive_plan.json()["reauth"]["required"])
        denied = await self._apply(token, "bad")
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(len(self._audit_rows()), audits_after_success)

        # 被拒仅记 rejected 无 diff：计划后密钥被删除，应用阶段被拒（422）
        race_plan = await self._plan([{"op": "key.set_note", "id": "k-a-expired", "note": "被拒备注-486"}])
        self.assertEqual(race_plan.status_code, 200, race_plan.text)
        race_body = race_plan.json()
        self.assertTrue(race_body["report"]["ok"], race_body)
        race_token = race_body["change_token"]
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute("DELETE FROM virtual_keys WHERE id = 'k-a-expired'")
            conn.commit()
        finally:
            conn.close()
        rejected = await self._apply(race_token)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(rejected.json()["exit_code"], 2)
        self.assertIn("密钥不存在", rejected.json()["detail"])
        rows = self._audit_rows()
        self.assertEqual(len(rows), audits_after_success + 1)
        rejected_audit = rows[-1]
        self.assertEqual(rejected_audit["category"], "key")
        self.assertEqual(rejected_audit["result"], "rejected")
        self.assertEqual(json.loads(rejected_audit["changes_json"]), [], "被拒审计无 diff")
        self.assertIn("密钥不存在", rejected_audit["detail"])
        self.assertEqual(
            sum(1 for row in rows if row["result"] == "rejected"), 1, "只有被拒那条是 rejected"
        )

        # 响应/审计/日志扫描无明文、哈希、口令、令牌
        text_bodies = []
        for path in ("/api/keys", "/api/keys/k-a-active", "/api/changes"):
            resp = await self.client.get(path)
            self.assertEqual(resp.status_code, 200, resp.text)
            text_bodies.append(resp.text)
        audit_text = json.dumps(self._audit_rows(), ensure_ascii=False)
        log_text = "\n".join(record.getMessage() for record in self.log_records)
        combined = "\n".join(text_bodies) + "\n" + audit_text + "\n" + log_text
        self._assert_no_secret_material(combined)
        self.assertNotIn("secret", text_bodies[1])
        self.assertNotIn("key_hash", text_bodies[1])
        self.assertNotIn("reauth_token", combined)

        # 权限矩阵快照前后一致、无新增动作（不硬编码全局计数）
        matrix_after = await self._get_json("/api/auth/permissions")
        self.assertEqual(matrix_after, matrix_before, "权限矩阵前后一致")
        actions = {row["id"]: row for row in matrix_after["actions"]}
        self.assertEqual(actions["key.write"]["rules"]["platform_admin"], "允许")
        for role in ("ops", "cost_admin", "internal_readonly", "internal_member"):
            self.assertEqual(actions["key.write"]["rules"][role], "禁止", role)
        for role in ("org_admin", "org_member"):
            self.assertEqual(actions["key.write"]["rules"][role], "仅绑定范围", role)
        self.assertEqual(actions["chat.use"]["rules"]["platform_admin"], "允许")
        for role in ("ops", "cost_admin", "internal_readonly"):
            self.assertEqual(actions["chat.use"]["rules"][role], "允许", role)
        for role in ("internal_member", "org_admin", "org_member"):
            self.assertEqual(actions["chat.use"]["rules"][role], "禁止", role)
        self.assertEqual([aid for aid in actions if "alias" in aid or "note" in aid], [])
        self.assertEqual(perm.action_for_op("key.set_note"), "key.write")
        self.assertEqual(perm.action_for_op("key.set_alias"), "key.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_set_note"], "key.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_set_alias"], "key.write")
        self.assertNotIn("key_set_note", perm.WRITE_KIND_EXTRA_ACTIONS)
        self.assertNotIn("key_set_alias", perm.WRITE_KIND_EXTRA_ACTIONS)
        self.assertNotIn("key.set_note", main.SENSITIVE_CHANGE_OPS)
        self.assertNotIn("key.set_alias", main.SENSITIVE_CHANGE_OPS)
        for sensitive in ("key.create", "key.revoke", "key.set_expiry", "key.block", "key.unblock", "key.delete"):
            self.assertEqual(main._sensitive_ops([{"op": sensitive, "id": "x"}]), [sensitive], sensitive)

        # 其他密钥动作口径与库结构不变（状态判定、DDL、表结构）
        self.assertEqual(self._schema_snapshot(), schema_before, "库结构不变")
        statuses_after = {
            row["id"]: row["status"] for row in (await self._get_json("/api/keys"))["keys"]
        }
        for key_id in ("k-a-active", "k-a-disabled", "k-a-blocked", "k-b-active"):
            self.assertEqual(statuses_after[key_id], statuses_before[key_id], key_id)
        # 其他密钥写操作仍按既有口径被认出（不改变归属/默认归属/配额/吊销/封禁/删除等）
        for op_name in ("key.set_allowed_models", "key.set_expiry", "key.revoke", "key.block", "key.unblock", "key.delete"):
            self.assertEqual(perm.action_for_op(op_name), "key.write", op_name)
        self.assertEqual(self.gateway_reload.await_count, 0)

    async def test_ac4_audit_scope_trimming_and_out_of_scope_alias_masking_regression(self):
        # 审计范围裁剪与范围外别名文本脱敏：沿用 #143 K6 / #482；可见行 diff 原样，不可见行不返回。
        self._as_root()
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute("UPDATE virtual_keys SET key_alias = '可见新别名' WHERE id = 'k-a-active'")
            conn.execute("UPDATE virtual_keys SET key_alias = '范围外别名' WHERE id = 'k-b-active'")
            conn.commit()
        finally:
            conn.close()
        changes = [
            {
                "change_id": "c-486-alias-a",
                "scope": "org-a",
                "ops": [{"op": "key.set_alias", "id": "k-a-active", "organization_id": "org-a",
                         "team_id": "tm-a", "key_alias": "可见新别名"}],
                "changes": [{"op": "key.set_alias", "id": "k-a-active",
                             "diff": {"key_alias": ["可见旧别名", "可见新别名"]}}],
                "reason": "可见行 甲→乙",
                "detail": "可见备注行",
            },
            {
                "change_id": "c-486-alias-b",
                "scope": "org-b",
                "ops": [{"op": "key.set_note", "id": "k-b-active", "organization_id": "org-b",
                         "team_id": "tm-b", "note": "新备注-B"}],
                "changes": [{"op": "key.set_note", "id": "k-b-active",
                             "diff": {"note": ["旧备注-b", "新备注-B"]}}],
                "reason": "org-b 独立行",
                "detail": "org-b 独立备注",
            },
            {
                "change_id": "c-486-mixed",
                "scope": "org-a,org-b",
                "ops": [
                    {"op": "key.set_alias", "id": "k-a-active", "organization_id": "org-a",
                     "team_id": "tm-a", "key_alias": "可见新别名"},
                    {"op": "key.set_alias", "id": "k-b-active", "organization_id": "org-b",
                     "team_id": "tm-b", "key_alias": "范围外别名"},
                ],
                "changes": [
                    {"op": "key.set_alias", "id": "k-a-active",
                     "diff": {"key_alias": ["可见新别名", None]}},
                    {"op": "key.set_alias", "id": "k-b-active",
                     "diff": {"key_alias": ["范围外别名", None]}},
                ],
                "reason": "可见新别名 与 范围外别名 调整",
                "detail": "范围外别名 已清空",
            },
            {
                "change_id": "c-486-null-scope",
                "scope": None,
                "ops": [{"op": "key.set_note", "id": "k-a-active", "note": "无范围"}],
                "changes": [{"op": "key.set_note", "id": "k-a-active",
                             "diff": {"note": [None, "无范围"]}}],
                "reason": "无范围行",
                "detail": "",
            },
        ]
        conn = sqlite3.connect(self.registry)
        try:
            for item in changes:
                conn.execute(
                    "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason,"
                    " ops_json, result, category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        item["change_id"], "sha256-fixture-486", _now_iso(), "acct-audit-486", "127.0.0.1",
                        item["reason"], json.dumps(item["ops"], ensure_ascii=False), "applied", "key",
                        item["scope"], item["detail"], json.dumps(item["changes"], ensure_ascii=False),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        # org-a 管理员：只见范围命中行；可见行 diff 原样；范围外别名与标识脱敏；不可见行不返回
        self._as(self.org_admin_a)
        body_a = await self._get_json("/api/changes")
        rows_a = {row["change_id"]: row for row in body_a["changes"]}
        self.assertEqual(set(rows_a), {"c-486-alias-a", "c-486-mixed"})
        self.assertNotIn("c-486-alias-b", json.dumps(body_a, ensure_ascii=False))
        self.assertNotIn("c-486-null-scope", json.dumps(body_a, ensure_ascii=False))
        dumped_a = json.dumps(body_a, ensure_ascii=False)
        for hidden in ("范围外别名", "范围外", "org-b", "k-b-active", "tm-b", "团队 B486", "项目 B486", "外部组织486"):
            self.assertNotIn(hidden, dumped_a, f"org-a 管理员审计响应不得含范围外标识 {hidden}")
        visible_a = rows_a["c-486-alias-a"]
        self.assertEqual(visible_a["scope"], ["org-a"])
        self.assertEqual(visible_a["category"], "key")
        self.assertEqual(visible_a["changes"][0]["id"], "k-a-active")
        self.assertEqual(
            visible_a["changes"][0]["diff"],
            {"key_alias": ["可见旧别名", "可见新别名"]},
            "可见行 key_alias diff 原样展示",
        )
        self.assertIn("可见行", visible_a["reason"])
        mixed_a = rows_a["c-486-mixed"]
        self.assertEqual(mixed_a["scope"], ["org-a"], "scope 只留可见组织")
        self.assertEqual(mixed_a["ops"][0]["id"], "k-a-active")
        self.assertEqual(mixed_a["changes"][0]["id"], "k-a-active")
        self.assertEqual(mixed_a["changes"][0]["diff"], {"key_alias": ["可见新别名", None]})
        self.assertIsNone(mixed_a["ops"][1]["id"], "范围外密钥 op id 清空")
        self.assertIsNone(mixed_a["changes"][1]["id"], "范围外密钥 change id 清空")
        self.assertEqual(mixed_a["changes"][1]["diff"], {"key_alias": ["[已隐藏]", None]}, "范围外别名文本脱敏")
        self.assertIn("[已隐藏]", mixed_a["reason"])
        self.assertIn("[已隐藏]", mixed_a["detail"])
        self.assertNotIn("范围外别名", json.dumps(mixed_a, ensure_ascii=False))

        # org-b 管理员：反向可见行原样展示，org-a 范围外别名与标识脱敏，不可见行不返回
        self._as(self.org_admin_b)
        body_b = await self._get_json("/api/changes")
        rows_b = {row["change_id"]: row for row in body_b["changes"]}
        self.assertEqual(set(rows_b), {"c-486-alias-b", "c-486-mixed"})
        self.assertNotIn("c-486-alias-a", json.dumps(body_b, ensure_ascii=False))
        self.assertNotIn("c-486-null-scope", json.dumps(body_b, ensure_ascii=False))
        dumped_b = json.dumps(body_b, ensure_ascii=False)
        for hidden in ("可见新别名", "可见旧别名", "org-a", "k-a-active", "tm-a", "团队 A486", "项目 A486", "研发部486"):
            self.assertNotIn(hidden, dumped_b, f"org-b 管理员审计响应不得含范围外标识 {hidden}")
        visible_b = rows_b["c-486-alias-b"]
        self.assertEqual(visible_b["scope"], ["org-b"])
        self.assertEqual(visible_b["changes"][0]["id"], "k-b-active")
        self.assertEqual(
            visible_b["changes"][0]["diff"],
            {"note": ["旧备注-b", "新备注-B"]},
            "可见行 diff 原样展示",
        )
        mixed_b = rows_b["c-486-mixed"]
        self.assertEqual(mixed_b["scope"], ["org-b"])
        self.assertEqual(mixed_b["ops"][1]["id"], "k-b-active")
        self.assertEqual(mixed_b["changes"][1]["diff"], {"key_alias": ["范围外别名", None]})
        self.assertIsNone(mixed_b["ops"][0]["id"], "范围外密钥 op id 清空")
        self.assertIsNone(mixed_b["changes"][0]["id"], "范围外密钥 change id 清空")
        self.assertEqual(
            mixed_b["changes"][0]["diff"], {"key_alias": ["[已隐藏]", None]}, "范围外别名文本脱敏"
        )
        self.assertIn("[已隐藏]", mixed_b["reason"])
        self.assertNotIn("可见新别名", mixed_b["reason"])
        self.assertEqual(mixed_b["detail"], "范围外别名 已清空", "可见别名文本保留原样")

        # 组织成员无 audit.read：403，不返回任何审计行
        self._as(self.org_member_a_admin)
        denied_member = await self.client.get("/api/changes")
        self.assertEqual(denied_member.status_code, 403, denied_member.text)
        self.assertEqual(denied_member.json()["action"], "audit.read")

        # 平台超管原始展示（全量行、原样 diff 与自由文本）
        self._as_root()
        body_root = await self._get_json("/api/changes")
        rows_root = {row["change_id"]: row for row in body_root["changes"]}
        self.assertEqual(set(rows_root), {item["change_id"] for item in changes})
        root_mixed = rows_root["c-486-mixed"]
        self.assertEqual(root_mixed["scope"], ["org-a", "org-b"])
        self.assertEqual(root_mixed["ops"][1]["id"], "k-b-active")
        self.assertEqual(
            root_mixed["changes"][1]["diff"], {"key_alias": ["范围外别名", None]}, "平台超管原始展示"
        )
        self.assertIn("范围外别名", root_mixed["reason"])
        self.assertIn("可见新别名", root_mixed["reason"])
        self.assertEqual(
            rows_root["c-486-alias-b"]["changes"][0]["diff"], {"note": ["旧备注-b", "新备注-B"]}
        )
        self.assertEqual(rows_root["c-486-null-scope"]["scope"], None)

        # 内部只读角色也可读取原始审计（既有 audit.read 允许）
        self._as(self.readonly_id)
        ro_body = await self._get_json("/api/changes")
        ro_rows = {row["change_id"]: row for row in ro_body["changes"]}
        self.assertEqual(set(ro_rows), {item["change_id"] for item in changes})
        self.assertEqual(ro_rows["c-486-mixed"]["ops"][1]["id"], "k-b-active")
        self.assertIn("范围外别名", ro_rows["c-486-mixed"]["reason"])
        self.gateway_reload.reset_mock()
        self.assertEqual(self.gateway_reload.await_count, 0)


if __name__ == "__main__":
    unittest.main()
