"""议题 #144：按归属类型管理密钥、查看详情并签发服务账号密钥（AC-1 至 AC-4 后端测试）。

测试方案：docs/test/144-按归属类型管理密钥.md。
只改测试与测试夹具，不改产品运行代码；所有密钥材料都是明显的测试哨兵。

- AC-1：`/api/keys` 与对话 `list_keys` 按四类归属（个人 / 团队成员 / 团队服务账号 / Agent，保留旧纯团队）
  与用户 / 团队 / 组织 / 项目 / Agent / 服务账号筛选、AND 组合、清空恢复可见范围全量、未知编号空结果、
  非法枚举 422/`ok:false` 可读提示不返回空列表；对话行增 `key_type`/`organization_id`/近况与顶层 `usage`，
  `status_text` 补「已封禁」；A2UI 列改版与 `SYSTEM_PROMPT` 规则；共享查询显式传范围，缺/无效上下文失败关闭零数据；
  最多 50 条 / 过滤后 `total` / 截断提示保留；返回白名单无哈希、明文与可用模型。
- AC-2：列表、详情与对话归属、状态、近况一致；服务账号详情 `is_service_account`；不存在与跨范围详情均 404
  `key_not_found` 且响应一致不泄露存在性；未登录 401、无效范围零可见数据；响应无敏感字段。
- AC-3：封禁 / 解封 / 删除经 `/api/change/plan` → 二次验证 → `/api/change/apply` 走网关桩：
  改前快照可查、无哈希与明文、不重载；取消、缺/错二次验证零变化；删除重放与再次删除同一编号都不恢复；
  页面与对话归属不可原地修改说明、伪造归属修改 op 在预览阶段被拒且零变化。
- AC-4：服务账号非法组合在预览被拒零落库无明文、成功签发无持有人用户字段；人员停用 / 移出团队 / 账号停用后
  服务账号密钥仍启用而个人与成员密钥失败关闭；服务账号不命中团队成员预算（字段与既有网关守卫）；
  成本管理员与无写权限角色直拒零变化；绑定范围管理员跨范围读写被拒零变化；绑定范围角色列表一致。

数据面真实立即失败关闭、上游零请求、重放与配额层由既有 gateway 用例守卫（见测试方案「失败证据」与「检索证据」）。
时间相对当前 UTC 生成，不写死绝对日期；身份库 / 管理库 / 登记库 / 用量库均为临时 SQLite。
"""

from __future__ import annotations

import copy
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings
from server.auth import context as auth_context
from server.auth import identity_sync
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!144"
WRONG_PASSWORD = "WrongPassw0rd!144"
# 明显测试哨兵：不是真实密钥，只用于零泄露断言。
PLAINTEXT_SENTINEL = "agw-144-sentinel-" + "s" * 64
HASH_PREFIX = "H144-SENTINEL-HASH-"

NOW = datetime.now(timezone.utc)
PAST_Z = (NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
TODAY = NOW.date().isoformat()


def _stamp(minutes_ago: int) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


KEY_VIEW_COLUMNS = (
    "id", "tenant_id", "enabled", "default_project_id", "default_application_id", "default_tool_id",
    "expires_at", "key_prefix", "created_at", "note", "allowed_models", "blocked", "key_alias",
    "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Ownership144Base(unittest.IsolatedAsyncioTestCase):
    """临时管理库 / 登记库 / 身份库 / 用量库 + 网关变更桩（按网关 admin apply 契约只动临时库）。"""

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
        self.root_id = self._make_account("root", "internal", "platform_admin")

        self._seed_registry()
        self._seed_keys_db()
        self._seed_usage_db()

        self.session_ctx = self._ctx(self.root_id, "root", "internal")
        self._applied_change_ids: set[str] = set()
        self._create_counter = 0
        self.run_admin_calls: list[tuple[dict, bool]] = []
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
            mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.session_ctx),
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            mock.patch.object(main, "_run_admin", side_effect=self._fake_run_admin),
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

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _make_account(self, login: str, kind: str, role: str | None) -> str:
        account, invite = self.store.create_account(login, kind, login.title(), created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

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
            "session_id": "sess-144-" + login,
        }

    def _bind_org_admin(self, login: str, org_id: str) -> str:
        """建一个外部账号并在身份库挂指定组织的组织管理员成员关系（范围角色由成员关系推出）。"""
        account_id = self._make_account(login, "external", None)
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled)"
                " VALUES (?,?,?,1)",
                (account_id, org_id, "org_admin"),
            )
            conn.commit()
        finally:
            conn.close()
        return account_id

    def _make_invalid_scope_account(self, login: str) -> str:
        """绑定范围角色但没有有效组织成员关系：范围无效、按失败关闭处理。"""
        return self._make_account(login, "external", "org_admin")

    def _as(self, account_id: str, login: str, kind: str = "internal") -> None:
        self.session_ctx = self._ctx(account_id, login, kind)

    def _as_root(self) -> None:
        self.session_ctx = self._ctx(self.root_id, "root", "internal")

    def _seed_registry(self) -> None:
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
            CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, source_ip TEXT,
                reason TEXT, ops_json TEXT, result TEXT, category TEXT, scope TEXT, detail TEXT,
                changes_json TEXT
            );
            """
        )
        conn.commit()
        conn.close()

    def _seed_keys_db(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            f"""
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
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');
            INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部');
            INSERT INTO users VALUES ('sub-a','t1','internal','alice','Alice','Alice',1,'active',NULL,NULL);
            INSERT INTO users VALUES ('sub-b','t1','internal','bob','Bob','Bob',1,'active',NULL,NULL);
            INSERT INTO users VALUES ('sub-off','t1','internal','carl','Carl','Carl',0,'disabled',NULL,NULL);
            INSERT INTO organization_memberships VALUES ('sub-a','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('sub-b','org-b','org_member',1);
            INSERT INTO organization_memberships VALUES ('sub-off','org-a','org_member',1);
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-indep','t1',NULL,'独立团队',NULL,NULL,1);
            INSERT INTO team_memberships VALUES ('tm-a','sub-a','user',1);
            INSERT INTO team_memberships VALUES ('tm-b','sub-b','user',1);
            INSERT INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1);
            INSERT INTO projects VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1);
            INSERT INTO projects VALUES ('p-indep','t1','tm-indep',NULL,'独立项目',NULL,1);
            INSERT INTO agents VALUES ('ag-a','t1','Agent A',1,0);
            """
        )
        rows = [
            # id, enabled, blocked, expires_at, created_at, key_prefix, user_id, org_id, team_id,
            # project_id, agent_id, is_sa, default_project_id
            ("k-member", 1, 0, None, _stamp(1), "agw-144-mem", "sub-a", "org-a", "tm-a", "p-a", None, 0, None),
            ("k-personal", 1, 0, None, _stamp(2), "agw-144-per", "sub-a", "org-a", None, None, None, 0, None),
            ("k-agent", 1, 0, None, _stamp(3), "agw-144-age", None, "org-a", None, None, "ag-a", 0, None),
            ("k-blocked", 1, 1, None, _stamp(4), "agw-144-blk", "sub-a", "org-a", None, None, None, 0, None),
            ("k-sa-a", 1, 0, None, _stamp(5), "agw-144-sa-a", None, "org-a", "tm-a", "p-a", None, 1, "p-a"),
            ("k-sa-b", 1, 0, None, _stamp(6), "agw-144-sa-b", None, "org-b", "tm-b", "p-b", None, 1, None),
            ("k-member-b", 1, 0, None, _stamp(7), "agw-144-mem-b", "sub-b", "org-b", "tm-b", "p-b", None, 0, None),
            ("k-team-legacy", 1, 0, None, None, "agw-144-team", None, "org-a", "tm-a", None, None, 0, None),
            ("k-expired", 1, 0, PAST_Z, None, "agw-144-exp", "sub-a", "org-a", None, None, None, 0, None),
            ("k-revoked", 0, 0, None, None, "agw-144-rev", "sub-a", "org-a", None, None, None, 0, None),
            ("k-user-off", 1, 0, None, None, "agw-144-usr-off", "sub-off", "org-a", None, None, None, 0, None),
            ("k-sa-null-org", 1, 0, None, None, "agw-144-sa-null", None, None, "tm-a", None, None, 1, None),
            ("k-org-b", 1, 0, None, None, "agw-144-org-b", "sub-b", "org-b", None, None, None, 0, None),
        ]
        for row in rows:
            self._insert_key_row(
                conn,
                id=row[0], enabled=row[1], blocked=row[2], expires_at=row[3], created_at=row[4],
                key_prefix=row[5], user_id=row[6], organization_id=row[7], team_id=row[8],
                project_id=row[9], agent_id=row[10], is_service_account=row[11],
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
            "default_application_id": None,
            "default_tool_id": None,
            "expires_at": None,
            "key_prefix": "agw-144-" + key_id,
            "created_at": None,
            "note": None,
            "allowed_models": "[]",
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
            f"INSERT INTO virtual_keys ({columns}) VALUES ({placeholders})",
            tuple(values.values()),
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
        last_used = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.executemany(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (TODAY, "org-a", "internal", "p-a", "", "k-member", "m-alpha", "p-a", "e1", 200, 3, 0, 0, 30, 12, 0, 0, last_used),
                (TODAY, "org-a", "internal", "p-a", "", "k-sa-a", "m-alpha", "p-a", "e1", 200, 1, 0, 0, 5, 2, 0, 0, last_used),
                (TODAY, "org-b", "external", "p-b", "", "k-member-b", "m-alpha", "p-b", "e1", 200, 4, 0, 0, 40, 16, 0, 0, last_used),
            ],
        )
        conn.commit()
        conn.close()

    # ── 网关变更桩 ──────────────────────────────────────────────────────────

    @staticmethod
    def _key_view(conn: sqlite3.Connection, key_id: str) -> dict | None:
        row = conn.execute(
            "SELECT " + ",".join(KEY_VIEW_COLUMNS) + " FROM virtual_keys WHERE id = ?", (key_id,)
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["enabled"] = bool(data["enabled"])
        data["blocked"] = bool(data["blocked"])
        data["is_service_account"] = bool(data["is_service_account"])
        return data

    def _validate_create(self, conn: sqlite3.Connection, op: dict) -> list[str]:
        errors: list[str] = []
        is_sa = bool(op.get("service_account"))
        user_id = str(op.get("user_id") or "")
        team_id = str(op.get("team_id") or "")
        agent_id = str(op.get("agent_id") or "")
        organization_id = str(op.get("organization_id") or "")
        project_id = str(op.get("project_id") or "")
        if is_sa:
            if user_id:
                errors.append("服务账号密钥必须指定 team_id，且 user_id 必须为空")
            elif not team_id:
                errors.append("服务账号密钥必须指定 team_id")
        elif not (user_id or team_id or agent_id):
            errors.append("至少要有 user_id / team_id / agent_id 中的一个")
        if team_id:
            team = conn.execute(
                "SELECT id, organization_id, enabled FROM teams WHERE id = ?", (team_id,)
            ).fetchone()
            if team is None:
                errors.append(f"团队不存在：{team_id}")
            else:
                if organization_id and team["organization_id"] and organization_id != team["organization_id"]:
                    errors.append("组织与团队不一致")
                if not is_sa and user_id:
                    membership = conn.execute(
                        "SELECT enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
                        (team_id, user_id),
                    ).fetchone()
                    if membership is None or not bool(membership["enabled"]):
                        errors.append("用户不在该团队中")
        if project_id and team_id:
            project = conn.execute("SELECT team_id FROM projects WHERE id = ?", (project_id,)).fetchone()
            if project is None:
                errors.append(f"项目不存在：{project_id}")
            elif project["team_id"] != team_id:
                errors.append("项目必须属于所选团队")
        if user_id:
            user = conn.execute("SELECT id, enabled, status FROM users WHERE id = ?", (user_id,)).fetchone()
            if user is None:
                errors.append("用户不存在")
            elif not bool(user["enabled"]) or user["status"] == "disabled":
                errors.append("用户已停用")
        if agent_id:
            agent = conn.execute("SELECT id FROM agents WHERE id = ?", (agent_id,)).fetchone()
            if agent is None:
                errors.append("Agent 不存在")
        return errors

    async def _fake_run_admin(self, doc: dict, plan_only: bool):
        self.run_admin_calls.append((copy.deepcopy(doc), plan_only))
        ops = doc.get("ops") or []
        change_id = str(doc.get("change_id") or "")
        if change_id in self._applied_change_ids:
            return 0, {
                "ok": True,
                "mode": "replay",
                "change_id": change_id,
                "replayed": True,
                "exit_code": 0,
                "changes": [],
                "errors": [],
                "reload_required": False,
                "notes": ["这份变更之前已经应用过，不重复执行。"],
            }, None, None

        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        changes: list[dict] = []
        errors: list[str] = []
        secret: str | None = None
        try:
            for op in ops:
                name = str(op.get("op") or "")
                if name == "key.create":
                    self._create_counter += 1
                    key_id = str(op.get("id") or f"vk-144-{self._create_counter}")
                    create_errors = self._validate_create(conn, op)
                    if create_errors:
                        errors.extend(create_errors)
                        changes.append({"op": "key.create", "id": key_id, "before": None, "after": None})
                        continue
                    after = {
                        "id": key_id,
                        "tenant_id": "t1",
                        "enabled": True,
                        "key_prefix": "agw-144-new" + str(self._create_counter),
                        "created_at": _now_iso(),
                        "user_id": op.get("user_id") or None,
                        "organization_id": op.get("organization_id") or None,
                        "team_id": op.get("team_id") or None,
                        "project_id": op.get("project_id") or None,
                        "agent_id": op.get("agent_id") or None,
                        "service_account": bool(op.get("service_account")),
                        "blocked": False,
                    }
                    changes.append({"op": "key.create", "id": key_id, "before": None, "after": after})
                    if not plan_only:
                        self._insert_key_row(
                            conn,
                            id=key_id,
                            key_prefix=after["key_prefix"],
                            created_at=after["created_at"],
                            user_id=op.get("user_id") or None,
                            organization_id=op.get("organization_id") or None,
                            team_id=op.get("team_id") or None,
                            project_id=op.get("project_id") or None,
                            agent_id=op.get("agent_id") or None,
                            is_service_account=1 if op.get("service_account") else 0,
                            expires_at=op.get("expires_at") or None,
                        )
                        secret = PLAINTEXT_SENTINEL
                elif name in ("key.block", "key.unblock", "key.delete"):
                    key_id = str(op.get("id") or "")
                    before = self._key_view(conn, key_id)
                    if before is None:
                        errors.append(f"密钥不存在：{key_id}")
                        changes.append({"op": name, "id": key_id, "before": None, "after": None})
                        continue
                    if name == "key.delete":
                        after = None
                    else:
                        after = dict(before)
                        after["blocked"] = name == "key.block"
                    changes.append({"op": name, "id": key_id, "before": before, "after": after})
                    if not plan_only:
                        if name == "key.block":
                            conn.execute("UPDATE virtual_keys SET blocked = 1 WHERE id = ?", (key_id,))
                        elif name == "key.unblock":
                            conn.execute("UPDATE virtual_keys SET blocked = 0 WHERE id = ?", (key_id,))
                        else:
                            conn.execute("DELETE FROM virtual_keys WHERE id = ?", (key_id,))
                else:
                    errors.append(f"未知操作：{name}")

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
            if plan_only or errors:
                return (0 if not errors else 2), report, None, None
            audit_conn = sqlite3.connect(self.registry)
            try:
                audit_conn.execute(
                    "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason,"
                    " ops_json, result, category, scope, detail, changes_json)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        change_id, "sha256-fixture", _now_iso(), str(doc.get("actor") or ""),
                        str(doc.get("source_ip") or ""), str(doc.get("reason") or ""),
                        json.dumps(ops, ensure_ascii=False), "applied", "key", "", "",
                        json.dumps(changes, ensure_ascii=False),
                    ),
                )
                audit_conn.commit()
            finally:
                audit_conn.close()
            conn.commit()
            self._applied_change_ids.add(change_id)
            return 0, report, None, secret
        finally:
            conn.close()

    # ── 断言与查询助手 ──────────────────────────────────────────────────────

    def _keys_snapshot(self) -> list[tuple]:
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute(
                "SELECT id, enabled, blocked, expires_at, user_id, organization_id, team_id, project_id,"
                " agent_id, is_service_account FROM virtual_keys ORDER BY id"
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
                    "SELECT change_id, actor, reason, ops_json, result, category, changes_json"
                    " FROM admin_changes ORDER BY rowid"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _key_row(self, key_id: str) -> dict | None:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def _update_keys_db(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _insert_extra(self, key_id: str, **fields) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            self._insert_key_row(conn, id=key_id, **fields)
            conn.commit()
        finally:
            conn.close()

    def _assert_no_secrets(self, text: str, label: str = "响应") -> None:
        self.assertNotIn(HASH_PREFIX, text, f"{label}不得包含密钥哈希哨兵")
        self.assertNotIn("key_hash", text, f"{label}不得包含 key_hash 字段")
        self.assertNotIn(PLAINTEXT_SENTINEL, text, f"{label}不得包含明文哨兵")

    async def _page_keys(self, params: dict | None = None) -> list[dict]:
        response = await self.client.get("/api/keys", params=params or {})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["keys"]

    async def _plan(self, ops: list[dict], reason: str = "议题 144 测试") -> httpx.Response:
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _reauth(self, change_token: str, password: str = PASSWORD) -> httpx.Response:
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": password}
        )

    async def _apply(self, change_token: str, proof: str | None = None) -> httpx.Response:
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": change_token}, headers=headers
        )

    async def _plan_and_proof(self, ops: list[dict]) -> tuple[dict, str]:
        plan = await self._plan(ops)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["reauth"]["required"], body)
        token = body["change_token"]
        self.assertTrue(token, body)
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        return body, issued.json()["reauth_token"]


class KeyOwnershipReadTests(Ownership144Base):
    """AC-1：页面接口与对话 list_keys 按归属筛选、组合、清空、非法拒绝与白名单。"""

    async def test_ac1_page_keys_filters_by_four_types_each_object_combinations_and_clear(self):
        all_ids = {row["id"] for row in await self._page_keys()}
        self.assertTrue({"k-personal", "k-member", "k-sa-a", "k-agent", "k-team-legacy"} <= all_ids)

        cases = [
            ({"type": "personal"}, {
                "k-personal", "k-blocked", "k-expired", "k-revoked", "k-user-off", "k-org-b",
            }),
            ({"type": "team_member"}, {"k-member", "k-member-b"}),
            ({"type": "team"}, {"k-team-legacy"}),
            ({"type": "service_account"}, {"k-sa-a", "k-sa-b", "k-sa-null-org"}),
            ({"type": "agent"}, {"k-agent"}),
            ({"service_account": "true"}, {"k-sa-a", "k-sa-b", "k-sa-null-org"}),
            ({"user": "sub-a"}, {"k-personal", "k-member", "k-blocked", "k-expired", "k-revoked"}),
            ({"team": "tm-a"}, {"k-member", "k-sa-a", "k-team-legacy", "k-sa-null-org"}),
            ({"org": "org-a"}, {
                "k-personal", "k-member", "k-agent", "k-blocked", "k-sa-a", "k-team-legacy",
                "k-expired", "k-revoked", "k-user-off", "k-sa-null-org",
            }),
            ({"project": "p-a"}, {"k-member", "k-sa-a"}),
            ({"agent": "ag-a"}, {"k-agent"}),
            ({"type": "team_member", "team": "tm-a", "org": "org-a", "user": "sub-a", "project": "p-a"}, {"k-member"}),
            ({"type": "service_account", "team": "tm-a", "project": "p-a"}, {"k-sa-a"}),
            ({"type": "agent", "agent": "ag-a", "org": "org-a"}, {"k-agent"}),
            ({"user": "no-such-user"}, set()),
            ({"agent": "no-such-agent"}, set()),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                rows = await self._page_keys(params)
                self.assertEqual({row["id"] for row in rows}, expected, params)

        excluding = await self._page_keys({"service_account": "false"})
        self.assertFalse({row["id"] for row in excluding} & {"k-sa-a", "k-sa-b", "k-sa-null-org"})
        self.assertEqual({row["id"] for row in excluding}, all_ids - {"k-sa-a", "k-sa-b", "k-sa-null-org"})

        cleared = await self._page_keys({})
        self.assertEqual({row["id"] for row in cleared}, all_ids)
        # 列表只展示脱敏信息，无哈希与明文
        response = await self.client.get("/api/keys")
        self._assert_no_secrets(response.text, "密钥列表")

    async def test_ac1_invalid_type_and_service_account_rejected_with_readable_detail_not_empty(self):
        bad_type = await self.client.get("/api/keys", params={"type": "bogus"})
        self.assertEqual(bad_type.status_code, 422, bad_type.text)
        body = bad_type.json()
        self.assertEqual(body.get("error"), "invalid_parameters")
        self.assertIn("type 只能是", body.get("detail", ""))
        self.assertIn("personal", body.get("detail", ""))
        self.assertIn("service_account", body.get("detail", ""))
        self.assertNotIn("keys", body, "非法 type 不得返回空列表冒充成功")

        bad_sa = await self.client.get("/api/keys", params={"service_account": "maybe"})
        self.assertEqual(bad_sa.status_code, 422, bad_sa.text)
        body = bad_sa.json()
        self.assertEqual(body.get("error"), "invalid_parameters")
        self.assertIn("service_account 只能是 true / false", body.get("detail", ""))
        self.assertNotIn("keys", body)

    async def test_ac1_chat_list_keys_filters_match_page_for_same_conditions_and_clear(self):
        conditions = [
            {},
            {"type": "personal"},
            {"type": "team_member"},
            {"type": "team"},
            {"type": "service_account"},
            {"type": "agent"},
            {"service_account": "true"},
            {"service_account": "false"},
            {"user": "sub-a"},
            {"team": "tm-a"},
            {"org": "org-a"},
            {"project": "p-a"},
            {"agent": "ag-a"},
            {"type": "team_member", "team": "tm-a", "org": "org-a", "user": "sub-a", "project": "p-a"},
            {"type": "service_account", "team": "tm-a", "service_account": "true"},
            {"user": "no-such-user"},
        ]
        for params in conditions:
            with self.subTest(params=params):
                page = await self._page_keys(params)
                tool = chat_tools.tool_list_keys(dict(params), self.session_ctx)
                self.assertTrue(tool.get("ok"), tool)
                self.assertEqual([row["id"] for row in tool["keys"]], [row["id"] for row in page], params)
                self.assertEqual(tool["total"], len(page), params)

    async def test_ac1_chat_list_keys_invalid_enum_rejected_with_readable_reason_no_rows(self):
        cases = [
            ({"type": "bogus"}, "type 只能是"),
            ({"service_account": "maybe"}, "service_account 只能是 true / false"),
            ({"status": "bogus"}, "status"),
        ]
        for args, needle in cases:
            with self.subTest(args=args):
                result = chat_tools.tool_list_keys(dict(args), self.session_ctx)
                self.assertFalse(result.get("ok"), result)
                self.assertIn(needle, str(result.get("error") or ""), result)
                self.assertFalse(result.get("keys"), "非法筛选值不得返回任何密钥行")
        unknown = chat_tools.tool_list_keys({"user": "no-such-user"}, self.session_ctx)
        self.assertTrue(unknown.get("ok"), unknown)
        self.assertEqual(unknown["keys"], [])
        self.assertEqual(unknown["total"], 0)

    async def test_ac1_chat_list_keys_new_fields_usage_status_text_and_whitelist(self):
        page_response = await self.client.get("/api/keys")
        self.assertEqual(page_response.status_code, 200, page_response.text)
        page_body = page_response.json()
        tool = chat_tools.tool_list_keys({}, self.session_ctx)
        self.assertTrue(tool.get("ok"), tool)
        page_rows = {row["id"]: row for row in page_body["keys"]}
        tool_rows = {row["id"]: row for row in tool["keys"]}
        self.assertEqual(set(tool_rows), set(page_rows))

        # 既有字段保留且与页面一致
        existing_fields = (
            "id", "key_prefix", "subject_id", "org_id", "user_id", "team_id", "project_id",
            "agent_id", "is_service_account", "status", "expires_at",
        )
        for key_id, page_row in page_rows.items():
            with self.subTest(key_id=key_id):
                tool_row = tool_rows[key_id]
                for field in existing_fields:
                    self.assertEqual(tool_row.get(field), page_row.get(field), (key_id, field))

        # 归属类型单一分类与行内新字段、近况字段与页面一致
        expected_types = {
            "k-personal": "personal",
            "k-member": "team_member",
            "k-member-b": "team_member",
            "k-team-legacy": "team",
            "k-sa-a": "service_account",
            "k-sa-b": "service_account",
            "k-agent": "agent",
        }
        for key_id, expected_type in expected_types.items():
            with self.subTest(key_type=key_id):
                self.assertEqual(tool_rows[key_id].get("key_type"), expected_type)

        member = tool_rows["k-member"]
        page_member = page_rows["k-member"]
        self.assertEqual(member.get("organization_id"), page_member.get("organization_id"))
        for field in ("last_used_at", "month_calls", "month_tokens_in", "month_tokens_out"):
            self.assertIn(field, member, f"用量库可用时行内应带近况字段 {field}")
            self.assertEqual(member.get(field), page_member.get(field), field)
        self.assertEqual(member["month_calls"], 3)
        self.assertEqual(member["month_tokens_in"], 30)
        self.assertEqual(member["month_tokens_out"], 12)

        # 顶层 usage 与页面同口径
        self.assertIn("usage", tool)
        page_usage = page_body.get("usage") or {}
        self.assertTrue(tool["usage"]["available"], tool["usage"])
        for field in ("available", "reason", "window_days", "month", "timezone_label"):
            self.assertIn(field, tool["usage"])
            self.assertEqual(tool["usage"].get(field), page_usage.get(field), field)

        # 封禁状态与文案、既有状态文案
        blocked = tool_rows["k-blocked"]
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["status_text"], "已封禁")
        self.assertEqual(tool_rows["k-expired"]["status_text"], "已过期")
        self.assertEqual(tool_rows["k-revoked"]["status_text"], "已吊销")
        self.assertEqual(tool_rows["k-user-off"]["status_text"], "用户已停用")
        self.assertEqual(tool_rows["k-member"]["status_text"], "启用中")

        # 白名单：不含哈希、明文与可用模型
        serialized = json.dumps(tool, ensure_ascii=False)
        self._assert_no_secrets(serialized, "对话 list_keys 结果")
        self.assertNotIn("allowed_models", serialized)

    async def test_ac1_chat_list_keys_usage_unavailable_omits_recent_fields_and_a2ui_says_unknown(self):
        missing_usage = Path(self.tmp.name) / "no-such-usage.db"
        with mock.patch.object(main, "USAGE_DB", str(missing_usage)):
            tool = chat_tools.tool_list_keys({}, self.session_ctx)
            self.assertTrue(tool.get("ok"), tool)
            self.assertFalse(tool["usage"]["available"])
            self.assertEqual(tool["usage"]["reason"], "usage_db_not_configured")
            row = next(item for item in tool["keys"] if item["id"] == "k-member")
            for field in ("last_used_at", "month_calls", "month_tokens_in", "month_tokens_out"):
                self.assertNotIn(field, row, "用量库不可用时行内不带近况字段")
            blocks, diag = chat_a2ui.blocks_for_tool("list_keys", tool, "p")
            self.assertEqual(diag, [])
            table = next(block for block in blocks if block.get("component") == "Table")
            columns = table["columns"]
            self.assertIn("近况", columns)
            # #247：密钥列合并别名后为「前缀…（别名）」/「前缀…」，按省略号前的前缀定位行（语义不变）。
            by_key = {str(item[0]).split("…", 1)[0]: item for item in table["rows"]}
            recent = by_key["agw-144-mem"][columns.index("近况")]
            self.assertEqual(recent, "算不出来")

    async def test_ac1_chat_list_keys_scope_trim_and_fail_closed_with_zero_rows(self):
        # 缺上下文 / 空上下文 / 无账号 / 无角色 / 绑定角色无成员关系一律 fail closed 零数据
        bound_none = self._make_invalid_scope_account("bound-none-144")
        bad_contexts = [
            None,
            {},
            {"account_id": None},
            {"account_id": "acc-unknown"},
            {"account_id": bound_none},
        ]
        for ctx in bad_contexts:
            with self.subTest(ctx=ctx):
                result = chat_tools.tool_list_keys({}, ctx)
                self.assertFalse(result.get("ok"), result)
                self.assertNotIn("TypeError", str(result.get("error") or ""), result)
                self.assertTrue(str(result.get("error") or "").strip(), "失败关闭应给可读原因")
                self.assertFalse(result.get("keys"), "失败关闭不得返回任何密钥行")
        with self.subTest("tool_list_keys 缺省参数"):
            result = chat_tools.tool_list_keys({})
            self.assertFalse(result.get("ok"), result)
            self.assertFalse(result.get("keys"))
        with self.subTest("dispatch 无账号上下文"):
            dispatched = chat_tools.dispatch("list_keys", {}, role="platform_admin")
            self.assertFalse(dispatched.get("ok"), dispatched)
            self.assertNotIn("TypeError", str(dispatched.get("error") or ""), dispatched)
            self.assertFalse(dispatched.get("keys"))

        # 内部不受限角色看全量
        root_tool = chat_tools.tool_list_keys({}, self.session_ctx)
        self.assertTrue(root_tool.get("ok"), root_tool)
        all_ids = {row["id"] for row in root_tool["keys"]}
        self.assertIn("k-org-b", all_ids)

        # 绑定范围管理员只看本组织，与页面同条件一致
        org_by_key = {
            row["id"]: (row.get("organization_id") or row.get("org_id")) for row in root_tool["keys"]
        }
        orgadmin_a = self._bind_org_admin("orgadmin-a", "org-a")
        orgadmin_b = self._bind_org_admin("orgadmin-b", "org-b")
        for account_id, login, org_ids in (
            (orgadmin_a, "orgadmin-a", {"org-a"}),
            (orgadmin_b, "orgadmin-b", {"org-b"}),
        ):
            with self.subTest(bound=login):
                self._as(account_id, login, "external")
                page = await self._page_keys({})
                tool = chat_tools.tool_list_keys({}, self.session_ctx)
                self.assertTrue(tool.get("ok"), tool)
                self.assertEqual({row["id"] for row in tool["keys"]}, {row["id"] for row in page})
                self.assertTrue(
                    {row["id"] for row in tool["keys"]} <= {
                        key_id for key_id in all_ids if org_by_key.get(key_id) in org_ids
                    },
                    "绑定范围角色不得看到范围外密钥",
                )
                self.assertFalse(
                    {row["id"] for row in tool["keys"]} & {
                        key_id for key_id in all_ids if org_by_key.get(key_id) not in org_ids
                    }
                )
        self._as_root()

    async def test_ac1_chat_list_keys_cap_50_total_filtered_and_hint_preserved(self):
        for index in range(55):
            self._insert_extra(
                f"k-bulk-{index:03d}", user_id="sub-a", organization_id="org-a",
                created_at=_stamp(10 + index),
            )
        page = await self._page_keys({"type": "personal", "user": "sub-a"})
        self.assertGreater(len(page), 50)
        tool = chat_tools.tool_list_keys({"type": "personal", "user": "sub-a"}, self.session_ctx)
        self.assertTrue(tool.get("ok"), tool)
        self.assertEqual(len(tool["keys"]), 50, "最多返回 50 条上限不变")
        self.assertEqual(tool["total"], len(page), "total 是筛选后总数")
        self.assertEqual([row["id"] for row in tool["keys"]], [row["id"] for row in page[:50]])

        summary = next(item["summary"] for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        self.assertIn("50", summary)
        self.assertIn("页面", summary)
        blocks, diag = chat_a2ui.blocks_for_tool("list_keys", tool, "p")
        self.assertEqual(diag, [])
        hints = [block.get("text", "") for block in blocks if block.get("component") == "Text"]
        self.assertTrue(any("50" in text and "页面" in text and "完整列表" in text for text in hints), hints)

    async def test_ac1_a2ui_columns_system_prompt_and_optional_contract_extension(self):
        tool = chat_tools.tool_list_keys({}, self.session_ctx)
        self.assertTrue(tool.get("ok"), tool)
        blocks, diag = chat_a2ui.blocks_for_tool("list_keys", tool, "p")
        self.assertEqual(diag, [])
        table = next(block for block in blocks if block.get("component") == "Table")
        # #247 已审设计（C-1/C-12）：列顺序 密钥、归属类型与对象、状态、近况、创建时间、到期、默认归属、备注；
        # 保留「无旧主体/组织列」与近况/到期语义断言。
        self.assertEqual(
            table["columns"],
            ["密钥", "归属类型与对象", "状态", "近况", "创建时间", "到期", "默认归属", "备注"],
        )
        self.assertNotIn("主体", table["columns"])
        self.assertNotIn("组织", table["columns"])
        columns = table["columns"]
        # 密钥列前缀…（别名）/前缀…：按省略号前的前缀定位行。
        by_key = {str(item[0]).split("…", 1)[0]: item for item in table["rows"]}
        sa_row = by_key["agw-144-sa-a"]
        self.assertIn("服务账号（无持有人）", sa_row[columns.index("归属类型与对象")])
        self.assertEqual(sa_row[columns.index("状态")], "启用中")
        recent = by_key["agw-144-mem"][columns.index("近况")]
        self.assertTrue(str(recent).strip(), "近况列不得为空")
        self.assertNotEqual(recent, "算不出来", "用量库可用时近况应带用量/最近使用信息")
        self.assertEqual(by_key["agw-144-exp"][columns.index("到期")], PAST_Z)
        self.assertEqual(by_key["agw-144-team"][columns.index("到期")], "永不过期")

        prompt = chat_routes.SYSTEM_PROMPT
        self.assertIn("list_keys", prompt)
        self.assertIn("归属", prompt)
        self.assertRegex(prompt, r"(归属|类型).{0,40}(筛选|查询)")
        self.assertIn("密钥归属不可原地修改，要换归属需轮换重签", prompt)
        self.assertRegex(prompt, r"(轮换|吊销)")
        self.assertRegex(prompt, r"(密钥详情|密钥).{0,30}(轮换|吊销)")

        declaration = next(item for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        self.assertEqual(declaration["required"], [])
        properties = declaration["properties"]
        for name in ("status", "type", "service_account", "user", "team", "org", "project", "agent"):
            self.assertIn(name, properties, f"list_keys 可选入参缺少 {name}")
        status_enum = properties["status"].get("enum") or []
        self.assertIn("blocked", status_enum)
        self.assertIn("org_missing", status_enum)
        self.assertIn("list_keys", chat_tools.handlers())
        self.assertEqual(perm.tool_action("list_keys"), "key.read")


class KeyDetailReadTests(Ownership144Base):
    """AC-2：详情与对话状态、无持有人、404 不泄露与范围失败关闭。"""

    async def test_ac2_page_detail_and_chat_match_status_ownership_usage_and_no_secrets(self):
        page_rows = {row["id"]: row for row in await self._page_keys()}
        tool = chat_tools.tool_list_keys({}, self.session_ctx)
        self.assertTrue(tool.get("ok"), tool)
        tool_rows = {row["id"]: row for row in tool["keys"]}

        expected_status = {
            "k-personal": "active",
            "k-member": "active",
            "k-sa-a": "active",
            "k-agent": "active",
            "k-blocked": "blocked",
            "k-expired": "expired",
            "k-revoked": "revoked",
            "k-user-off": "user_disabled",
        }
        for key_id, status in expected_status.items():
            with self.subTest(key_id=key_id):
                detail = await self.client.get(f"/api/keys/{key_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                key = detail.json()["key"]
                self.assertEqual(page_rows[key_id]["status"], status)
                self.assertEqual(key["status"], status)
                self.assertEqual(tool_rows[key_id]["status"], status)
                self.assertEqual(tool_rows[key_id]["status_text"], tool_rows[key_id]["status_text"].strip())
                self.assertEqual(key["key_prefix"], page_rows[key_id]["key_prefix"])
                if key_id == "k-sa-a":
                    self.assertTrue(key["is_service_account"])
                    self.assertIsNone(key["user_id"])
                detail_text = detail.text
                self._assert_no_secrets(detail_text, f"密钥详情 {key_id}")
                self.assertNotIn(PLAINTEXT_SENTINEL, detail_text)

        detail_sa = await self.client.get("/api/keys/k-sa-a")
        key = detail_sa.json()["key"]
        page_sa = page_rows["k-sa-a"]
        self.assertEqual(key["month_calls"], page_sa["month_calls"])
        self.assertEqual(key["month_tokens_in"], page_sa["month_tokens_in"])
        self.assertEqual(key["month_tokens_out"], page_sa["month_tokens_out"])
        self.assertEqual(key["last_used_at"], page_sa["last_used_at"])
        self.assertEqual(tool_rows["k-sa-a"]["organization_id"], page_sa["organization_id"])

    async def test_ac2_detail_nonexistent_and_cross_scope_both_404_key_not_found_without_leak(self):
        self._as_root()
        missing = await self.client.get("/api/keys/no-such-key")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json(), {"error": "key_not_found"})

        orgadmin_a = self._bind_org_admin("orgadmin-a", "org-a")
        self._as(orgadmin_a, "orgadmin-a", "external")
        own = await self.client.get("/api/keys/k-member")
        self.assertEqual(own.status_code, 200, own.text)
        cross = await self.client.get("/api/keys/k-member-b")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(cross.json(), missing.json(), "跨范围与不存在必须同一 404 口径")
        self.assertNotIn("k-member-b", cross.text)
        self.assertNotIn("agw-144-mem-b", cross.text)
        self._assert_no_secrets(cross.text, "跨范围详情 404")
        self._as_root()

    async def test_ac2_keys_api_requires_session_and_invalid_scope_returns_zero_rows(self):
        with mock.patch.object(main, "_session", return_value=None):
            anonymous = await self.client.get("/api/keys")
            self.assertEqual(anonymous.status_code, 401, anonymous.text)
            anonymous_detail = await self.client.get("/api/keys/k-personal")
            self.assertEqual(anonymous_detail.status_code, 401, anonymous_detail.text)

        # 路由收到无效范围：零可见数据（空列表），详情按未找到不泄露
        self._as_root()
        with mock.patch.object(
            main.bindings_module,
            "scope_for_ctx",
            return_value={"invalid": True, "reason": "no_binding"},
        ):
            zero = await self.client.get("/api/keys")
            self.assertEqual(zero.status_code, 200, zero.text)
            self.assertEqual(zero.json()["keys"], [], "无效范围必须零可见数据")
            hidden = await self.client.get("/api/keys/k-personal")
            self.assertEqual(hidden.status_code, 404, hidden.text)
            self.assertEqual(hidden.json(), {"error": "key_not_found"})

        # 绑定角色但无有效成员关系：权限层即拒绝且无任何密钥数据
        bound_none = self._make_invalid_scope_account("bound-none-144")
        self._as(bound_none, "bound-none", "external")
        denied = await self.client.get("/api/keys")
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertNotIn("k-personal", denied.text)
        self.assertNotIn("agw-144", denied.text)
        self._as_root()


class KeyLifecycleWriteTests(Ownership144Base):
    """AC-3：封禁 / 解封 / 删除立即生效链、重放与重复删除、归属不可修改。"""

    async def test_ac3_block_unblock_delete_chain_reauth_cancel_audit_snapshot_and_no_reload(self):
        self._as_root()
        ops = [{"op": "key.block", "id": "k-personal"}]
        plan = await self._plan(ops)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["key.block"])
        self.assertFalse(body["report"]["reload_required"])
        self.assertEqual(body["confirm"]["reload"], "不需要重载")
        self._assert_no_secrets(plan.text, "封禁计划")
        change = body["report"]["changes"][0]
        self.assertEqual(change["before"]["blocked"], False)
        self.assertEqual(change["after"]["blocked"], True)
        self.assertNotIn("key_hash", json.dumps(change, ensure_ascii=False))
        token = body["change_token"]
        self.assertTrue(token)

        # 取消（只预览不应用）与缺二次验证：零变化
        before = self._keys_snapshot()
        audit_before = len(self._audit_rows())
        cancelled = await self._apply(token)
        self.assertEqual(cancelled.status_code, 403, cancelled.text)
        self.assertEqual(cancelled.json()["error"], "reauth_required")
        self.assertEqual(self._keys_snapshot(), before)
        self.assertEqual(len(self._audit_rows()), audit_before)

        # 错误当前密码：拒绝并零变化
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        rejected = await self._apply(token, "not-a-real-proof")
        self.assertEqual(rejected.status_code, 403, rejected.text)
        self.assertEqual(self._keys_snapshot(), before)
        self.assertEqual(len(self._audit_rows()), audit_before)

        # 正确二次验证：应用成功，立即写库、不重载、审计可查且无哈希与明文
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        applied = await self._apply(token, issued.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertFalse(applied_body["reload"]["called"])
        self.assertNotIn("secret", applied_body)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self._key_row("k-personal")["blocked"], 1)
        audits = self._audit_rows()
        self.assertEqual(len(audits), audit_before + 1)
        snapshot = audits[-1]
        self.assertEqual(snapshot["category"], "key")
        self.assertIn("key.block", snapshot["ops_json"])
        before_snapshot = json.loads(snapshot["changes_json"])[0]["before"]
        self.assertEqual(before_snapshot["id"], "k-personal")
        self.assertIn("user_id", before_snapshot)
        self.assertNotIn("key_hash", snapshot["changes_json"])
        self._assert_no_secrets(snapshot["changes_json"], "封禁审计")
        self._assert_no_secrets(applied.text, "封禁应用响应")

        tool_row = {
            row["id"]: row for row in chat_tools.tool_list_keys({}, self.session_ctx)["keys"]
        }["k-personal"]
        self.assertEqual(tool_row["status"], "blocked")
        self.assertEqual(tool_row["status_text"], "已封禁")

        # 解封：同样二次验证，恢复 immediate
        unblock_body, unblock_proof = await self._plan_and_proof([{"op": "key.unblock", "id": "k-personal"}])
        self.assertEqual(unblock_body["reauth"]["ops"], ["key.unblock"])
        unblocked = await self._apply(unblock_body["change_token"], unblock_proof)
        self.assertEqual(unblocked.status_code, 200, unblocked.text)
        self.assertFalse(unblocked.json()["reload"]["called"])
        self.gateway_reload.assert_not_awaited()
        self.assertEqual(self._key_row("k-personal")["blocked"], 0)

        # 删除：物理删除、审计保留改前快照、无哈希明文、不重载
        delete_plan_body, delete_proof = await self._plan_and_proof([{"op": "key.delete", "id": "k-personal"}])
        delete_change = delete_plan_body["report"]["changes"][0]
        self.assertEqual(delete_change["before"]["id"], "k-personal")
        self.assertIsNone(delete_change["after"])
        self.assertNotIn("key_hash", delete_plan_body["report"]["changes"][0]["before"])
        delete_token = delete_plan_body["change_token"]
        deleted = await self._apply(delete_token, delete_proof)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertFalse(deleted.json()["reload"]["called"])
        self.gateway_reload.assert_not_awaited()
        self.assertIsNone(self._key_row("k-personal"))
        self.assertNotIn("k-personal", {row["id"] for row in await self._page_keys()})
        gone_detail = await self.client.get("/api/keys/k-personal")
        self.assertEqual(gone_detail.status_code, 404, gone_detail.text)
        delete_audit = self._audit_rows()[-1]
        self.assertIn("key.delete", delete_audit["ops_json"])
        delete_changes = json.loads(delete_audit["changes_json"])
        self.assertEqual(delete_changes[0]["before"]["id"], "k-personal")
        self.assertIsNone(delete_changes[0]["after"])
        self.assertNotIn("key_hash", delete_audit["changes_json"])
        self._assert_no_secrets(delete_audit["changes_json"], "删除审计")

        # 重放同一删除变更（同一令牌再应用）：422 且网关不再执行、密钥不恢复
        apply_calls_before = len([1 for _, plan_only in self.run_admin_calls if not plan_only])
        replay = await self._apply(delete_token, "any-proof")
        self.assertIn(replay.status_code, (403, 422), replay.text)
        self.assertEqual(len([1 for _, plan_only in self.run_admin_calls if not plan_only]), apply_calls_before)
        self.assertIsNone(self._key_row("k-personal"), "重放不得恢复已删除密钥")

        # 再次删除同一编号：预览以「密钥不存在」拒绝，不签发令牌，零变化
        audit_count = len(self._audit_rows())
        again = await self._plan([{"op": "key.delete", "id": "k-personal"}])
        self.assertEqual(again.status_code, 200, again.text)
        again_body = again.json()
        self.assertFalse(again_body["report"]["ok"])
        self.assertTrue(any("密钥不存在" in item for item in again_body["report"]["errors"]), again_body)
        self.assertIsNone(again_body["change_token"])
        self.assertIsNone(self._key_row("k-personal"))
        self.assertEqual(len(self._audit_rows()), audit_count)

    async def test_ac3_ownership_change_rejected_page_chat_and_forged_ops_zero_change(self):
        self._as_root()
        before = self._keys_snapshot()
        audit_before = len(self._audit_rows())
        forged_ops = [
            {"op": "key.set_owner", "id": "k-personal", "user_id": "sub-b"},
            {"op": "key.update_ownership", "id": "k-personal", "team_id": "tm-b"},
            {"op": "key.set_team", "id": "k-personal", "team_id": "tm-b"},
            {"op": "key.move", "id": "k-personal", "organization_id": "org-b"},
        ]
        for op in forged_ops:
            with self.subTest(op=op["op"]):
                response = await self._plan([op])
                self.assertIn(response.status_code, (200, 403, 422), response.text)
                body = response.json()
                self.assertIsNone(body.get("change_token"), "伪造归属 op 不得签发确认令牌")
                if response.status_code == 200:
                    self.assertFalse(body["report"]["ok"], body)
                    self.assertTrue(body["report"]["errors"], "预览阶段按无效变更文档拒绝")
                else:
                    self.assertIn(
                        body.get("error"), ("forbidden", "change_document_rejected", "invalid_ops")
                    )
                self.assertEqual(self._keys_snapshot(), before)
                self.assertEqual(len(self._audit_rows()), audit_before)
        self.assertTrue(
            all(plan_only for _, plan_only in self.run_admin_calls),
            "伪造归属 op 只允许到预览，不得进入应用",
        )

        # 对话没有修改归属的写表单或操作
        ops = {str(meta.get("op")) for meta in chat_write.WRITE_KINDS.values()}
        for forbidden in ("key.set_owner", "key.update_ownership", "key.set_team", "key.move"):
            self.assertNotIn(forbidden, ops)
        self.assertNotIn("key_set_owner", chat_write.WRITE_KINDS)
        self.assertNotIn("key_update_ownership", chat_write.WRITE_KINDS)

        # 对话系统提示词给出明确不可修改说明与轮换重签路径
        prompt = chat_routes.SYSTEM_PROMPT
        self.assertIn("密钥归属不可原地修改，要换归属需轮换重签", prompt)
        self.assertRegex(prompt, r"轮换")
        self.assertRegex(prompt, r"(吊销|重签)")

        # 页面与编辑/签发表单的不可修改说明由前端测试守卫（见 keyOwnership144.test.mjs）
        self._assert_no_secrets(json.dumps(self._keys_snapshot(), ensure_ascii=False))


class ServiceAccountAndScopeTests(Ownership144Base):
    """AC-4：服务账号入口与人员解耦、权限边界与筛选一致。"""

    async def test_ac4_service_account_invalid_combinations_rejected_and_success_has_no_holder(self):
        self._as_root()
        invalid_cases = [
            (
                "service_with_user",
                {"op": "key.create", "id": "vk-144-bad1", "service_account": True, "user_id": "sub-a", "team_id": "tm-a", "organization_id": "org-a"},
                "服务账号",
            ),
            (
                "service_without_team",
                {"op": "key.create", "id": "vk-144-bad2", "service_account": True, "organization_id": "org-a"},
                "服务账号",
            ),
            (
                "no_owner",
                {"op": "key.create", "id": "vk-144-bad3", "organization_id": "org-a"},
                "至少",
            ),
            (
                "project_cross_team",
                {"op": "key.create", "id": "vk-144-bad4", "service_account": True, "team_id": "tm-a", "organization_id": "org-a", "project_id": "p-indep"},
                "项目",
            ),
        ]
        before = self._keys_snapshot()
        audit_before = len(self._audit_rows())
        for label, op, needle in invalid_cases:
            with self.subTest(case=label):
                plan = await self._plan([op])
                if plan.status_code == 422:
                    text = json.dumps(plan.json(), ensure_ascii=False)
                    self.assertIn(needle, text)
                    self.assertNotIn("change_token", plan.json())
                else:
                    self.assertEqual(plan.status_code, 200, plan.text)
                    body = plan.json()
                    self.assertFalse(body["report"]["ok"], body)
                    self.assertTrue(any(needle in item for item in body["report"]["errors"]), body)
                    self.assertIsNone(body["change_token"])
                self._assert_no_secrets(plan.text, f"非法组合 {label}")
                self.assertEqual(self._keys_snapshot(), before, "非法组合不得落库")
                self.assertEqual(len(self._audit_rows()), audit_before, "非法组合不得写审计")

        # 独立团队服务账号补选组织：签发成功，无持有人用户字段，明文只在应用时返回一次
        op = {
            "op": "key.create", "id": "vk-144-sa-ok", "service_account": True,
            "team_id": "tm-indep", "organization_id": "org-a", "project_id": "p-indep",
        }
        plan_body, proof = await self._plan_and_proof([op])
        self.assertNotIn(PLAINTEXT_SENTINEL, json.dumps(plan_body, ensure_ascii=False))
        self.assertNotIn("secret", plan_body)
        applied = await self._apply(plan_body["change_token"], proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        created = applied.json()
        self.assertEqual(created.get("secret"), PLAINTEXT_SENTINEL)
        row = self._key_row("vk-144-sa-ok")
        self.assertEqual(row["is_service_account"], 1)
        self.assertIsNone(row["user_id"])
        self.assertEqual(row["team_id"], "tm-indep")
        self.assertEqual(row["organization_id"], "org-a")
        audit_blob = json.dumps(self._audit_rows(), ensure_ascii=False)
        self.assertNotIn(PLAINTEXT_SENTINEL, audit_blob)
        self.assertNotIn(HASH_PREFIX, audit_blob)

        page_row = {row["id"]: row for row in await self._page_keys()}["vk-144-sa-ok"]
        self.assertTrue(page_row["is_service_account"])
        self.assertIsNone(page_row["user_id"])
        tool_row = {
            row["id"]: row for row in chat_tools.tool_list_keys({}, self.session_ctx)["keys"]
        }["vk-144-sa-ok"]
        self.assertEqual(tool_row["key_type"], "service_account")
        self.assertIsNone(tool_row["user_id"])
        # 服务账号无 user_id，团队/成员预算的 team_id:user_id 键不可能命中它
        self.assertIsNone(row["user_id"])

        # 列表中仅服务账号 / 排除服务账号两线结果一致
        for args in ({"service_account": "true"}, {"service_account": "false"}):
            page_ids = [row["id"] for row in await self._page_keys(args)]
            tool_ids = [row["id"] for row in chat_tools.tool_list_keys(dict(args), self.session_ctx)["keys"]]
            self.assertEqual(tool_ids, page_ids, args)

    async def test_ac4_personnel_changes_keep_service_account_and_fail_closed_personal_member(self):
        self._as_root()
        # 人员停用（身份库用户停用）：个人/成员密钥状态失败关闭，服务账号密钥仍启用
        self._update_keys_db("UPDATE users SET enabled = 0, status = 'disabled' WHERE id = 'sub-a'")
        page = {row["id"]: row for row in await self._page_keys()}
        self.assertEqual(page["k-member"]["status"], "user_disabled")
        self.assertEqual(page["k-personal"]["status"], "user_disabled")
        self.assertEqual(page["k-sa-a"]["status"], "active")
        self._update_keys_db("UPDATE users SET enabled = 1, status = 'active' WHERE id = 'sub-a'")

        # 移出团队（团队成员关系停用）：成员密钥失败关闭，服务账号密钥仍启用
        self._update_keys_db("UPDATE team_memberships SET enabled = 0 WHERE team_id = 'tm-a' AND user_id = 'sub-a'")
        page = {row["id"]: row for row in await self._page_keys()}
        self.assertEqual(page["k-member"]["status"], "team_member_disabled")
        self.assertEqual(page["k-sa-a"]["status"], "active")
        self._update_keys_db("UPDATE team_memberships SET enabled = 1 WHERE team_id = 'tm-a' AND user_id = 'sub-a'")

        # 账号停用级联（管理面同步）：只停非服务账号密钥，服务账号密钥保留
        ok = identity_sync.sync_account_status(
            str(self.keys),
            {
                "id": "sub-a",
                "login_name": "alice",
                "display_name": "Alice",
                "kind": "internal",
                "status": "disabled",
            },
        )
        self.assertTrue(ok)
        self.assertEqual(self._key_row("k-personal")["enabled"], 0)
        self.assertEqual(self._key_row("k-member")["enabled"], 0)
        sa_row = self._key_row("k-sa-a")
        self.assertEqual(sa_row["enabled"], 1)
        self.assertEqual(sa_row["is_service_account"], 1)
        self.assertIsNone(sa_row["user_id"])
        page = {row["id"]: row for row in await self._page_keys()}
        self.assertEqual(page["k-personal"]["status"], "revoked")
        self.assertEqual(page["k-member"]["status"], "revoked")
        self.assertEqual(page["k-sa-a"]["status"], "active")
        tool = {row["id"]: row for row in chat_tools.tool_list_keys({}, self.session_ctx)["keys"]}
        self.assertEqual(tool["k-sa-a"]["status"], "active")
        self.assertEqual(tool["k-personal"]["status"], "revoked")
        self.assertEqual(tool["k-member"]["status"], "revoked")

    async def test_ac4_no_key_write_roles_rejected_zero_change_and_readonly_reads(self):
        before = self._keys_snapshot()
        audit_before = len(self._audit_rows())
        for account_id, login, role in (
            (self._make_account("cost144", "internal", "cost_admin"), "cost144", "cost_admin"),
            (self._make_account("ops144", "internal", "ops"), "ops144", "ops"),
            (self._make_account("readonly144", "internal", "internal_readonly"), "readonly144", "internal_readonly"),
            (self._make_account("member144", "internal", "internal_member"), "member144", "internal_member"),
        ):
            with self.subTest(role=role):
                self._as(account_id, login, "internal" if role != "internal_member" else "internal")
                page = await self.client.get("/api/keys")
                self.assertIn(page.status_code, (200, 403), page.text)
                for ops in (
                    [{"op": "key.block", "id": "k-personal"}],
                    [{"op": "key.delete", "id": "k-personal"}],
                    [{"op": "key.create", "service_account": True, "team_id": "tm-a", "organization_id": "org-a"}],
                ):
                    plan = await self._plan(ops)
                    self.assertEqual(plan.status_code, 403, (role, ops, plan.text))
                    self.assertEqual(plan.json().get("error"), "forbidden")
                    self.assertNotIn("change_token", plan.json())
                self.assertEqual(self._keys_snapshot(), before)
                self.assertEqual(len(self._audit_rows()), audit_before)
                self.assertEqual(self.run_admin_calls, [])
        self._as_root()

    async def test_ac4_bound_scope_admin_cross_scope_rejected_zero_change_and_in_scope_works(self):
        before = self._keys_snapshot()
        audit_before = len(self._audit_rows())
        orgadmin_a = self._bind_org_admin("orgadmin-a", "org-a")
        self._as(orgadmin_a, "orgadmin-a", "external")

        page_ids = {row["id"] for row in await self._page_keys()}
        self.assertIn("k-personal", page_ids)
        self.assertNotIn("k-member-b", page_ids)
        self.assertNotIn("k-sa-b", page_ids)

        cross_ops = [
            [{"op": "key.block", "id": "k-member-b"}],
            [{"op": "key.delete", "id": "k-sa-b"}],
            [{"op": "key.unblock", "id": "k-org-b"}],
            [{"op": "key.create", "service_account": True, "team_id": "tm-b", "organization_id": "org-b"}],
        ]
        for ops in cross_ops:
            with self.subTest(ops=ops):
                plan = await self._plan(ops)
                self.assertEqual(plan.status_code, 403, plan.text)
                self.assertEqual(plan.json().get("error"), "forbidden")
                self.assertEqual(self._keys_snapshot(), before)
                self.assertEqual(len(self._audit_rows()), audit_before)

        # 本范围操作成功并记审计
        plan_body, proof = await self._plan_and_proof([{"op": "key.block", "id": "k-personal"}])
        applied = await self._apply(plan_body["change_token"], proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-personal")["blocked"], 1)
        self.assertEqual(len(self._audit_rows()), audit_before + 1)
        audits = self._audit_rows()
        self.assertEqual(audits[-1]["actor"], orgadmin_a)
        self._as_root()

    async def test_ac4_chat_tool_permissions_unchanged_and_evidence_redacted(self):
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat_routes._tool_allowed(role, "list_keys", {}), role)
            self.assertIn(
                "list_keys",
                {item["function"]["name"] for item in chat_routes._tool_schemas(role)},
                role,
            )
        for role in ("internal_member", "org_admin", "org_member"):
            self.assertFalse(chat_routes._tool_allowed(role, "list_keys", {}), role)
        denied = chat_routes.run_tool("list_keys", {}, role="org_admin")
        self.assertFalse(denied["ok"], denied)
        self.assertIn("权限", denied["error"], denied)
        self.assertNotIn("keys", denied)

        # 既有白名单与工具名、动作映射不变
        self.assertEqual(perm.tool_action("list_keys"), "key.read")
        declaration = next(item for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        self.assertEqual(declaration["required"], [])
        self.assertIn("最多返回 50 条", declaration["summary"])
        self.assertIn("页面", declaration["summary"])
        self.assertIn("完整列表", declaration["summary"])

        # 两线响应与审计证据无哈希、明文
        self._as_root()
        self._assert_no_secrets((await self.client.get("/api/keys")).text, "证据：列表")
        self._assert_no_secrets(
            json.dumps(chat_tools.tool_list_keys({}, self.session_ctx), ensure_ascii=False),
            "证据：对话列表",
        )


if __name__ == "__main__":
    unittest.main()
