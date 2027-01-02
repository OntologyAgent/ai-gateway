"""议题 #209：对话表单轮换密钥与再认证确认（测试方案 docs/test/209-对话表单轮换密钥与再认证确认.md）。

只写测试、测试夹具与按网关 admin apply 契约的模拟(Mock)，不改产品实现；覆盖设计确认的
共用轮换前置（`key.create` + `key.set_expiry` 组合）与两线（对话表单 / 页面）共用口径：
- AC-1：平台超管对话表单默认 72 小时与自定义参数（宽限期含小数、项目/应用/工具/备注/新到期）、
  主体隐藏继承旧密钥、预览两条改前改后与免重载、取消/缺错二次验证零变化、应用后新密钥字段与
  表单一致、旧密钥到期按 min(原到期, 现在+宽限期)（原到期更早不延长、永不过期设宽限截止）、
  宽限期内可用/到点不可认证、明文只在 apply 顶层出现一次且列表/详情/审计/日志/导出无明文与哈希、
  同令牌重放 422 change_token_used 不重发明文、审计分类 key 两条改前改后；页面线（只改宽限期/
  备注/新到期，项目应用工具继承）与对话线共用同一链路与宽限规则。
- AC-2：逐角色权限矩阵与入口（平台超管/绑定组织管理员/绑定组织成员/运维/成本管理员/内部只读/
  内部成员/无绑定账号）、真实权限夹具与动态工具清单对比、`/api/chat*` 与 `/api/forms/*` 判权；
  绑定角色范围外与不存在目标统一 403 out_of_scope 同文案不回显、零变化；平台超管不存在/非法目标
  同 403 同文案；缺/错/过期/复用/计划不匹配二次验证零变化；应用阶段前置位于二次验证核销之前
  （拒绝不消耗凭证）；两线权限/二次验证/状态前置/失败文案/审计一致。
- AC-3：直接提交轮换组合对 25 状态口径（用 key_status 动态核对，不写死全局计数）全部非 active
  旧密钥在计划与应用均 422 change_document_rejected、逐字原因与对话预填一致、零落库/不签 token/
  不调用网关/不写审计；到期上界（不晚于原到期、不晚于当前+8760 小时）与等号边界；应用阶段不
  重复卡下限；网关层新密钥项目/应用/工具非法整单零变化与 rejected 审计；单条 key.set_expiry、
  单条 key.create、批量吊销、封禁/解封不受前置影响；旧库/旧模型失败关闭口径；审计无敏感。

时间全部相对当前 UTC 生成（now±窗口），不写死绝对日期；明文/哈希/口令均为明显测试哨兵；
临时 SQLite 由 TemporaryDirectory 收尾清理；不读 .local/ 或 keys/，不打印真实密钥。
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import sqlite3
import time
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
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.core import key_status as key_status_mod
from server.system import change_flow

PASSWORD = "StrongPassw0rd!209"
WRONG_PASSWORD = "WrongPassw0rd!209"
# 明显测试哨兵：不是真实密钥，只用于明文出现次数与零泄露断言。
PLAINTEXT_SENTINEL = "agw-209-sentinel-" + "s" * 48
HASH_PREFIX = "H209-SENTINEL-"
PREFIX_PREFIX = "agw209-"

OUT_OF_SCOPE_MESSAGE = "密钥不存在或不在可操作范围"
REASON_REVOKED = "这把密钥已停用或吊销，不能轮换"
REASON_BLOCKED = "这把密钥已被临时封禁，解封后才能轮换"
UPPER_ORIGINAL_DETAIL = "旧密钥新到期不能晚于原到期（原到期更早时保持原到期，不延长）"
UPPER_8760_DETAIL = "旧密钥新到期不能晚于当前时刻加 8760 小时（宽限期上限）"

PUBLIC_KEY_FIELDS = (
    "id",
    "enabled",
    "expires_at",
    "key_prefix",
    "created_at",
    "note",
    "allowed_models",
    "blocked",
    "key_alias",
    "user_id",
    "organization_id",
    "team_id",
    "project_id",
    "agent_id",
    "is_service_account",
    "default_project_id",
    "default_application_id",
    "default_tool_id",
)

NEW_MODEL_TABLES = {
    "users": ("id", "tenant_id", "enabled", "status"),
    "teams": ("id", "tenant_id", "organization_id", "enabled"),
    "organization_memberships": ("user_id", "organization_id", "enabled"),
    "team_memberships": ("team_id", "user_id", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "enabled"),
    "agents": ("id", "tenant_id", "enabled", "kill_switch"),
    "organizations": ("id", "tenant_id", "enabled"),
}


def _utc(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_utc_z(value: str) -> str:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _shift_utc(value: str, delta: timedelta) -> str:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (parsed + delta).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reason_expired(expires_at: str) -> str:
    return "这把密钥已经过期（%s），不能轮换" % expires_at


def _reason_status(status: str) -> str:
    return "这把密钥当前状态为「%s」，不能轮换" % chat_tools.STATUS_TEXT[status]


# ── 临时库夹具 ──────────────────────────────────────────────────────────────

_IDENTITY_DDL = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
    name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT
);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT,
    display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE organization_memberships (
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
);
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
    name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE agents (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT,
    enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE dictionary_entries (
    kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER
);
"""


def _keys_table_ddl(with_expiry_column: bool) -> str:
    expires = "expires_at TEXT," if with_expiry_column else ""
    return f"""
CREATE TABLE virtual_keys (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, key_prefix TEXT,
    enabled INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0,
    {expires}
    created_at TEXT, note TEXT, allowed_models TEXT, key_alias TEXT,
    user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
    is_service_account INTEGER NOT NULL DEFAULT 0,
    default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, metadata TEXT
);
"""


def _batch_validate_create(conn: sqlite3.Connection, op: dict) -> list[str]:
    """按网关 check_key_issue 口径校验 key.create 归属与默认归属引用（假实现）。"""
    conn.row_factory = sqlite3.Row
    errors: list[str] = []
    user_id = str(op.get("user_id") or "")
    team_id = str(op.get("team_id") or "")
    agent_id = str(op.get("agent_id") or "")
    org_id = str(op.get("organization_id") or "")
    project_id = str(op.get("project_id") or "")
    app_id = str(op.get("application_id") or "")
    tool_id = str(op.get("tool_id") or "")
    is_sa = bool(op.get("service_account"))

    def row(table: str, row_id: str):
        return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()

    if is_sa and (user_id or not team_id):
        errors.append("签发校验失败：团队服务账号必须无用户且有团队")
    if not (user_id or team_id or agent_id):
        errors.append("签发校验失败：缺少归属用户 / 团队 / Agent")
    tenant = None
    user = row("users", user_id) if user_id else None
    if user_id:
        if user is None:
            errors.append(f"签发校验失败：用户 {user_id} 不存在")
        elif not user["enabled"] or user["status"] == "disabled":
            errors.append(f"签发校验失败：用户 {user_id} 已停用")
        else:
            tenant = user["tenant_id"]
    team = row("teams", team_id) if team_id else None
    if team_id:
        if team is None:
            errors.append(f"签发校验失败：团队 {team_id} 不存在")
        elif not team["enabled"]:
            errors.append(f"签发校验失败：团队 {team_id} 已停用")
        else:
            tenant = tenant or team["tenant_id"]
    if agent_id:
        agent = row("agents", agent_id)
        if agent is None:
            errors.append(f"签发校验失败：Agent {agent_id} 不存在")
        elif not agent["enabled"] or agent["kill_switch"]:
            errors.append(f"签发校验失败：Agent {agent_id} 已停用")
        else:
            tenant = tenant or agent["tenant_id"]
    if project_id:
        if not team_id:
            errors.append("签发校验失败：个人与 Agent 密钥不支持项目")
        project = row("projects", project_id)
        if project is None:
            errors.append(f"签发校验失败：项目 {project_id} 不存在")
        elif not project["enabled"]:
            errors.append(f"签发校验失败：项目 {project_id} 已停用")
        elif team_id and project["team_id"] != team_id:
            errors.append(f"签发校验失败：项目 {project_id} 不属于团队 {team_id}")
    if org_id:
        org = row("organizations", org_id)
        if org is None:
            errors.append(f"签发校验失败：组织 {org_id} 不存在")
        elif not org["enabled"]:
            errors.append(f"签发校验失败：组织 {org_id} 已停用")
        else:
            tenant = tenant or org["tenant_id"]
    if team is not None and org_id and team["organization_id"] != org_id:
        errors.append("签发校验失败：组织与团队归属不一致")
    if user_id and org_id:
        membership = conn.execute(
            "SELECT enabled FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
            (user_id, org_id),
        ).fetchone()
        if membership is None:
            errors.append("签发校验失败：用户不在该组织")
        elif not membership["enabled"]:
            errors.append("签发校验失败：组织成员关系已停用")
    if user_id and team_id:
        membership = conn.execute(
            "SELECT enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
            (team_id, user_id),
        ).fetchone()
        if membership is None:
            errors.append("签发校验失败：用户不在该团队")
        elif not membership["enabled"]:
            errors.append("签发校验失败：团队成员关系已停用")
    tenant = tenant or "t1"
    for kind, value, label in (("application", app_id, "应用"), ("tool", tool_id, "工具")):
        if not value:
            continue
        entry = conn.execute(
            "SELECT * FROM dictionary_entries WHERE kind = ? AND id = ?", (kind, value)
        ).fetchone()
        if entry is None:
            errors.append(f"签发校验失败：默认{label} {value} 不存在")
        elif not entry["enabled"]:
            errors.append(f"签发校验失败：默认{label} {value} 已停用")
        elif entry["tenant_id"] != tenant:
            errors.append(f"签发校验失败：默认{label} {value} 不属于同一租户")
    return errors


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
            upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE admin_changes (
            change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, source_ip TEXT,
            reason TEXT, ops_json TEXT, result TEXT, category TEXT, scope TEXT, detail TEXT,
            changes_json TEXT
        );
        INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);
        INSERT INTO endpoints VALUES (
            'e-alpha','deepseek','m-alpha','openai_chat','m-alpha','https://example.invalid','chat',10,1
        );
        INSERT INTO settings (key, value) VALUES ('usage.day_offset', '+00:00');
        """
    )
    conn.commit()
    conn.close()


def _usage_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE usage_daily (
            day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL,
            project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
            model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL,
            status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
            rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
            cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
            PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id,
                         model, provider, endpoint_id, status_code)
        );
        INSERT INTO usage_meta (key, value) VALUES ('day_offset_minutes', '0');
        """
    )
    conn.commit()
    conn.close()


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _new_model_ready(conn: sqlite3.Connection) -> bool:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, required in NEW_MODEL_TABLES.items():
        if table not in tables or not set(required).issubset(_columns(conn, table)):
            return False
    return True


def _audit_changes(changes: list[dict]) -> list[dict]:
    out = []
    for change in changes:
        before, after = change.get("before"), change.get("after")
        diff: dict = {}
        if before is None and after:
            for name, value in after.items():
                if name == "id":
                    continue
                if value is not None and value != "" and value is not False:
                    diff[name] = [None, value]
        elif before and after:
            for name in sorted(set(before) | set(after)):
                if name == "id":
                    continue
                if before.get(name) != after.get(name):
                    diff[name] = [before.get(name), after.get(name)]
        out.append({"op": change["op"], "id": change["id"], "diff": diff})
    return out


def _row_snapshot(conn: sqlite3.Connection, key_id: str) -> dict | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT " + ", ".join(PUBLIC_KEY_FIELDS) + " FROM virtual_keys WHERE id = ?", (key_id,)
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    for field in ("enabled", "blocked", "is_service_account"):
        if field in out:
            out[field] = bool(out[field])
    return out


class RotationPrecheck209Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root_dir = Path(self.tmp.name)
        self.admin = self.root_dir / "admin.db"
        self.registry = self.root_dir / "reg.db"
        self.keys = self.root_dir / "keys.db"
        self.keys_legacy = self.root_dir / "keys-legacy.db"
        self.keys_old_model = self.root_dir / "keys-old-model.db"
        self.keys_missing = self.root_dir / "keys-missing.db"
        self.keys_dir = self.root_dir / "keys-dir"
        self.keys_dir.mkdir()
        self.usage = self.root_dir / "usage.db"

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        self.root_id = self._new_account("root", "internal", "platform_admin", bootstrap=True)
        self.ops_id = self._new_account("ops209", "internal", "ops")
        self.cost_id = self._new_account("cost209", "internal", "cost_admin")
        self.readonly_id = self._new_account("readonly209", "internal", "internal_readonly")
        self.intmember_id = self._new_account("intmember209", "internal", "internal_member")
        self.orgadmin_id = self._new_account("orgadmin209", "external", None)
        self.orgmember_id = self._new_account("orgmember209", "external", None)
        self.nobind_id = self._new_account("nobind209", "external", "org_admin")

        now = datetime.now(timezone.utc)
        self.past_at = (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.future_at = (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.short_at = (now + timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.long_at = (now + timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%SZ")

        self._seed_full_db(self.keys, with_expiry_column=True)
        self._seed_full_db(self.keys_legacy, with_expiry_column=False)
        self._seed_old_model_db(self.keys_old_model)
        _registry_db(self.registry)
        _usage_db(self.usage)

        self.ctx = self._ctx(self.root_id, "root", "internal")
        self.gateway_sees_expiry = True
        self.run_admin_calls: list[dict] = []
        self.apply_docs: list[dict] = []
        self.reload_calls: list[str] = []
        self.gateway_now = _utc(timedelta(hours=2))

        async def fake_gateway_reload():
            self.reload_calls.append("reload")
            return {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

        async def fake_gateway_sees_expiry():
            return self.gateway_sees_expiry

        async def fake_run_admin(doc: dict, plan_only: bool):
            return self._fake_admin(doc, plan_only)

        self.record_reload = mock.AsyncMock()
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_gateway_sees_expiry", side_effect=fake_gateway_sees_expiry),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_used_tokens", {}),
            mock.patch.object(change_flow, "_used_tokens", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(60, 10, 300)),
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

    # ── 夹具构造 ────────────────────────────────────────────────────────────

    def _new_account(self, login: str, kind: str, role: str | None, *, bootstrap: bool = False) -> str:
        creator = "bootstrap" if bootstrap else self.root_id
        account, invite = self.store.create_account(login, kind, login, created_by=creator)
        self.store.accept_invite(invite["token"], PASSWORD)
        if role:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

    def _seed_full_db(self, path: Path, *, with_expiry_column: bool) -> None:
        conn = sqlite3.connect(path)
        conn.executescript(_IDENTITY_DDL)
        conn.executescript(_keys_table_ddl(with_expiry_column))
        conn.executemany(
            "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES (?,?,?,?,?)",
            [
                ("org-a", "t1", "internal", 1, "组织 A"),
                ("org-b", "t1", "external", 1, "组织 B"),
                ("org-off", "t1", "internal", 0, "停用组织"),
                ("org-t2", "t2", "internal", 1, "租户二组织"),
                ("org-badkind", "t2", "partner", 1, "类型不支持组织"),
            ],
        )
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                ("u-ok", "t1", "internal", "u-ok", "用户 OK", "用户 OK", 1, "active"),
                ("u-off", "t1", "internal", "u-off", "停用用户", "停用用户", 0, "disabled"),
                ("u-status-off", "t1", "internal", "u-status-off", "状态停用", "状态停用", 1, "disabled"),
                ("u-mem-off", "t1", "internal", "u-mem-off", "成员关系停用", "成员关系停用", 1, "active"),
                ("u-nomem", "t1", "internal", "u-nomem", "无组织成员", "无组织成员", 1, "active"),
                ("u-t2", "t2", "internal", "u-t2", "租户二用户", "租户二用户", 1, "active"),
                ("u-teammem-off", "t1", "internal", "u-teammem-off", "团队成员停用", "团队成员停用", 1, "active"),
                ("u-noteam-mem", "t1", "internal", "u-noteam-mem", "非团队成员", "非团队成员", 1, "active"),
                ("u-b", "t1", "internal", "u-b", "组织 B 用户", "组织 B 用户", 1, "active"),
            ],
        )
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                ("u-ok", "org-a", "org_member", 1),
                ("u-off", "org-a", "org_member", 1),
                ("u-status-off", "org-a", "org_member", 1),
                ("u-mem-off", "org-a", "org_member", 0),
                ("u-teammem-off", "org-a", "org_member", 1),
                ("u-noteam-mem", "org-a", "org_member", 1),
                ("u-b", "org-b", "org_member", 1),
                # 管理面账号绑定（#209 逐角色真实权限夹具）
                (self.intmember_id, "org-a", "org_member", 1),
                (self.orgadmin_id, "org-a", "org_admin", 1),
                (self.orgmember_id, "org-a", "org_member", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("tm-a", "t1", "org-a", "团队 A", "team-a", None, 1),
                ("tm-a2", "t1", "org-a", "团队 A2", "team-a2", None, 1),
                ("tm-off", "t1", "org-a", "停用团队", "team-off", None, 0),
                ("tm-other-org", "t1", "org-b", "团队 B", "team-b", None, 1),
                ("tm-indep", "t1", None, "独立团队", None, None, 1),
                ("tm-org-off", "t1", "org-off", "停用组织团队", None, None, 1),
                ("tm-off-org-off", "t1", "org-off", "停用组织停用团队", None, None, 0),
                ("tm-t2", "t2", "org-a", "租户二团队", None, None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "u-ok", "user", 1),
                ("tm-a", "u-off", "user", 1),
                ("tm-a", "u-status-off", "user", 1),
                ("tm-a", "u-teammem-off", "user", 0),
                ("tm-a2", "u-ok", "user", 1),
                ("tm-other-org", "u-b", "admin", 1),
                # 绑定组织成员（团队管理员）：仅 tm-a 可管理
                ("tm-a", self.orgmember_id, "admin", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("p-a", "t1", "tm-a", "proj-a", "项目 A", None, 1),
                ("p-off", "t1", "tm-a", "proj-off", "停用项目", None, 0),
                ("p-other-team", "t1", "tm-other-org", "proj-b", "他团队项目", None, 1),
                ("p-b", "t1", "tm-other-org", "proj-b2", "组织 B 项目", None, 1),
                ("p-t2", "t2", "tm-a", "proj-t2", "租户二项目", None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES (?,?,?,?,?)",
            [
                ("ag-a", "t1", "Agent A", 1, 0),
                ("ag-off", "t1", "Agent 停用", 0, 0),
                ("ag-iso", "t1", "Agent 隔离", 1, 1),
                ("ag-t2", "t2", "Agent 租户二", 1, 0),
            ],
        )
        conn.executemany(
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES (?,?,?,?,?)",
            [
                ("application", "app-209", "t1", "应用 209", 1),
                ("application", "app-off", "t1", "停用应用", 0),
                ("tool", "tool-209", "t1", "工具 209", 1),
                ("tool", "tool-off", "t1", "停用工具", 0),
            ],
        )

        def spec(key_id: str, expected: str, **overrides) -> dict:
            row = {
                "id": key_id,
                "tenant_id": "t1",
                "enabled": 1,
                "blocked": 0,
                "expires_at": None,
                "user_id": "u-ok",
                "organization_id": "org-a",
                "team_id": "tm-a",
                "project_id": "p-a",
                "agent_id": None,
                "is_service_account": 0,
                "default_project_id": None,
                "default_application_id": None,
                "default_tool_id": None,
                "expected": expected,
            }
            row.update(overrides)
            return row

        specs = [
            spec("k-active", "active"),
            spec("k-future-expiry", "active", expires_at=self.future_at),
            spec("k-revoked", "revoked", enabled=0, blocked=1, expires_at=self.past_at),
            spec("k-blocked", "blocked", blocked=1, expires_at=self.past_at),
            spec("k-expiry-invalid", "expiry_invalid", expires_at="not-a-time"),
            spec("k-expired", "expired", expires_at=self.past_at),
            spec("k-service-account-invalid", "service_account_invalid", is_service_account=1,
                 user_id=None, agent_id="ag-a"),
            spec("k-owner-missing", "key_owner_missing", user_id=None, team_id=None, project_id=None,
                 organization_id="org-a"),
            spec("k-team-missing", "team_missing", user_id=None, team_id="tm-ghost", project_id=None,
                 organization_id="org-a"),
            spec("k-project-missing", "project_missing", project_id="p-ghost"),
            spec("k-project-team-mismatch", "project_team_mismatch", project_id="p-other-team"),
            spec("k-agent-missing", "agent_missing", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-ghost", organization_id="org-a"),
            spec("k-org-team-mismatch", "organization_team_mismatch", organization_id="org-b",
                 project_id=None),
            spec("k-org-missing", "org_missing", user_id=None, team_id="tm-indep", project_id=None,
                 organization_id=None),
            spec("k-org-kind-invalid", "organization_kind_invalid", user_id="u-ok", team_id=None,
                 project_id=None, organization_id="org-badkind"),
            spec("k-tenant-mismatch", "tenant_mismatch", user_id="u-t2", team_id=None, project_id=None,
                 organization_id="org-a"),
            spec("k-tenant-org", "tenant_mismatch", user_id="u-ok", team_id=None, project_id=None,
                 organization_id="org-t2"),
            spec("k-tenant-team", "tenant_mismatch", user_id=None, team_id="tm-t2", project_id=None,
                 organization_id=None),
            spec("k-tenant-project", "tenant_mismatch", project_id="p-t2"),
            spec("k-tenant-agent", "tenant_mismatch", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-t2", organization_id="org-a"),
            spec("k-user-missing", "user_missing", user_id="u-ghost"),
            spec("k-user-disabled", "user_disabled", user_id="u-off"),
            spec("k-user-status-disabled", "user_disabled", user_id="u-status-off"),
            spec("k-org-member-missing", "org_member_missing", user_id="u-nomem", team_id=None,
                 project_id=None, organization_id="org-a"),
            spec("k-org-member-disabled", "org_member_disabled", user_id="u-mem-off", team_id=None,
                 project_id=None, organization_id="org-a"),
            spec("k-team-member-missing", "team_member_missing", user_id="u-noteam-mem", project_id=None),
            spec("k-team-member-disabled", "team_member_disabled", user_id="u-teammem-off", project_id=None),
            spec("k-team-disabled", "team_disabled", user_id=None, team_id="tm-off", project_id=None,
                 organization_id=None),
            spec("k-project-disabled", "project_disabled", project_id="p-off"),
            spec("k-agent-disabled", "agent_disabled", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-off", organization_id="org-a"),
            spec("k-agent-isolated", "agent_disabled", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-iso", organization_id="org-a"),
            spec("k-org-disabled", "org_disabled", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-a", organization_id="org-off"),
            spec("k-revoked-blocked-expired", "revoked", enabled=0, blocked=1, expires_at=self.past_at),
            spec("k-empty-user", "user_missing", user_id="", team_id=None, project_id=None,
                 organization_id="org-a"),
            spec("k-org-b-only", "active", user_id="u-b", team_id="tm-other-org", project_id="p-b",
                 organization_id="org-b", expires_at=self.future_at),
            spec("k-a-other-team", "active", user_id="u-ok", team_id="tm-a2", project_id=None,
                 organization_id="org-a", expires_at=self.future_at),
            # #209 轮换用启用中夹具（带默认归属与相对到期）
            spec(
                "k-rot-a", "active", expires_at=self.future_at,
                default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
            ),
            spec(
                "k-rot-null", "active", expires_at=None,
                default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
            ),
            spec(
                "k-rot-short", "active", expires_at=self.short_at,
                default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
            ),
            spec(
                "k-rot-long", "active", expires_at=self.long_at,
                default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
            ),
            spec(
                "k-rot-team", "active", expires_at=self.future_at,
                default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
            ),
            spec(
                "k-rot-agent", "active", user_id=None, team_id=None, project_id=None,
                agent_id="ag-a", organization_id="org-a", expires_at=self.future_at,
                default_application_id="app-209", default_tool_id="tool-209",
            ),
            spec(
                "k-rot-sa", "active", is_service_account=1, user_id=None, team_id="tm-a",
                project_id="p-a", organization_id=None, expires_at=self.future_at,
                default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
            ),
            spec("k-batch-1", "active", expires_at=self.future_at),
            spec("k-batch-2", "active", expires_at=self.future_at),
        ]
        if not with_expiry_column:
            specs = [
                spec(
                    "k-legacy-active", "active",
                    default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
                ),
                spec(
                    "k-legacy-revoked", "revoked", enabled=0, blocked=1,
                    default_project_id="p-a", default_application_id="app-209", default_tool_id="tool-209",
                ),
            ]
        for row in specs:
            columns = [
                "id", "tenant_id", "key_hash", "key_prefix", "enabled", "blocked",
                "created_at", "note", "allowed_models", "key_alias", "user_id", "organization_id",
                "team_id", "project_id", "agent_id", "is_service_account",
                "default_project_id", "default_application_id", "default_tool_id", "metadata",
            ]
            values = [
                row["id"], row["tenant_id"], HASH_PREFIX + row["id"], PREFIX_PREFIX + row["id"],
                row["enabled"], row["blocked"], _utc(-timedelta(days=1)), "旧备注", "[]", "",
                row["user_id"], row["organization_id"], row["team_id"], row["project_id"],
                row["agent_id"], row["is_service_account"], row["default_project_id"],
                row["default_application_id"], row["default_tool_id"], None,
            ]
            if with_expiry_column:
                columns.insert(6, "expires_at")
                values.insert(6, row["expires_at"])
            placeholders = ",".join("?" for _ in columns)
            conn.execute(
                f"INSERT INTO virtual_keys ({','.join(columns)}) VALUES ({placeholders})", values
            )
        conn.commit()
        conn.close()

    def _seed_old_model_db(self, path: Path) -> None:
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE organization_memberships (
                user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER,
                PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER,
                key_prefix TEXT, expires_at TEXT, blocked INTEGER DEFAULT 0,
                user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,
                agent_id TEXT, is_service_account INTEGER DEFAULT 0
            );
            """
        )
        conn.execute("INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部')")
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?, 'org-a', 'org_admin', 1)",
            (self.orgadmin_id,),
        )
        old_expires = _utc(timedelta(hours=2))
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, blocked, "
            "user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
            "VALUES ('k-old-model','t1',?,1,'agw-old',?,0,'u-ok','org-a','tm-a','p-a',NULL,0)",
            (HASH_PREFIX + "k-old-model", old_expires),
        )
        conn.commit()
        conn.close()
        self.old_model_expires = old_expires

    def _ctx(self, account_id: str, login_name: str, kind: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login_name,
            "display_name": login_name,
            "kind": kind,
            "session_id": "sess-209",
        }

    def _as(self, account_id: str, login_name: str, kind: str) -> None:
        self.ctx = self._ctx(account_id, login_name, kind)

    def _role_of(self, account_id: str | None = None) -> str | None:
        target = account_id or self.root_id
        stored = self.perm.get_role(target)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
            return stored
        derived = bindings.derived_org_role(main, target)
        return derived if derived is not None else stored

    # ── 网关 admin apply 桩（按真实网关契约与状态语义模拟）────────────────────

    def _fake_admin(self, doc: dict, plan_only: bool) -> tuple[int, dict | None, str, str | None]:
        self.run_admin_calls.append(
            {"doc": json.loads(json.dumps(doc, ensure_ascii=False)), "plan_only": plan_only}
        )
        raw_path = main.KEYS_DB or ""
        keys_path = Path(raw_path) if raw_path else None
        if keys_path is None or not keys_path.is_file():
            return (
                4,
                {"ok": False, "errors": ["身份库不可用"], "changes": [], "reload_required": False},
                "exit 4",
                None,
            )
        ops = [op for op in doc.get("ops", []) if isinstance(op, dict)]
        conn = sqlite3.connect(keys_path)
        conn.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            cols = _columns(conn, "virtual_keys") if "virtual_keys" in tables else set()
            if not _new_model_ready(conn):
                report = {
                    "ok": False,
                    "errors": [
                        "身份库未完成新身份模型迁移（缺少 users/teams/organizations 等表或列），"
                        "先运行 admin migrate --keys <path> 补齐"
                    ],
                    "changes": [],
                    "reload_required": False,
                }
                if not plan_only:
                    self._insert_audit(
                        self.registry, doc, [], result="rejected", detail=report["errors"][0]
                    )
                return (2, report, "exit 2", None)
            if "expires_at" not in cols and any(
                (op.get("op") == "key.create" and op.get("expires_at"))
                or op.get("op") == "key.set_expiry"
                for op in ops
            ):
                report = {
                    "ok": False,
                    "errors": ["缺少列：virtual_keys.expires_at（无法写入到期时间）"],
                    "changes": [],
                    "reload_required": False,
                }
                if not plan_only:
                    self._insert_audit(
                        self.registry, doc, [], result="rejected", detail=report["errors"][0]
                    )
                return (2, report, "exit 2", None)

            errors: list[str] = []
            for op in ops:
                name = op.get("op")
                if name == "key.create":
                    errors.extend(_batch_validate_create(conn, op))
                elif name in ("key.set_expiry", "key.revoke", "key.block", "key.unblock"):
                    key_id = str(op.get("id") or "")
                    found = (
                        conn.execute("SELECT id FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
                        if key_id
                        else None
                    )
                    if found is None:
                        errors.append("密钥不存在：" + key_id)
                else:
                    errors.append("未支持的测试操作：" + str(name))
            if errors:
                report = {"ok": False, "errors": errors, "changes": [], "reload_required": False}
                if not plan_only:
                    self._insert_audit(
                        self.registry, doc, [], result="rejected", detail="；".join(errors)
                    )
                return (2, report, "exit 2", None)

            changes: list[dict] = []
            secret = None
            for op in ops:
                name = op.get("op")
                if name == "key.create":
                    key_id = str(op.get("id") or ("k-gw-" + str(doc.get("change_id") or "x")[-8:]))
                    expires = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                    after = {
                        "id": key_id,
                        "tenant_id": "t1",
                        "enabled": True,
                        "expires_at": expires,
                        "key_prefix": "agw-new",
                        "created_at": self.gateway_now,
                        "note": op.get("note") or "",
                        "user_id": op.get("user_id"),
                        "organization_id": op.get("organization_id"),
                        "team_id": op.get("team_id"),
                        "project_id": op.get("project_id"),
                        "agent_id": op.get("agent_id"),
                        "is_service_account": bool(op.get("service_account")),
                        "blocked": False,
                        "default_project_id": op.get("project_id"),
                        "default_application_id": op.get("application_id"),
                        "default_tool_id": op.get("tool_id"),
                    }
                    changes.append({"op": "key.create", "id": key_id, "before": None, "after": after})
                elif name == "key.set_expiry":
                    key_id = str(op.get("id") or "")
                    before = _row_snapshot(conn, key_id)
                    normalized = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                    after = {**before, "expires_at": normalized}
                    changes.append({"op": "key.set_expiry", "id": key_id, "before": before, "after": after})
                elif name == "key.revoke":
                    key_id = str(op.get("id") or "")
                    before = _row_snapshot(conn, key_id)
                    after = {**before, "enabled": False}
                    changes.append({"op": "key.revoke", "id": key_id, "before": before, "after": after})
                elif name in ("key.block", "key.unblock"):
                    key_id = str(op.get("id") or "")
                    before = _row_snapshot(conn, key_id)
                    after = {**before, "blocked": name == "key.block"}
                    changes.append({"op": name, "id": key_id, "before": before, "after": after})
            if plan_only:
                return (
                    0,
                    {
                        "ok": True,
                        "mode": "plan",
                        "change_id": doc.get("change_id"),
                        "replayed": False,
                        "exit_code": 0,
                        "changes": changes,
                        "errors": [],
                        "reload_required": False,
                    },
                    "exit 0",
                    None,
                )
            try:
                conn.execute("BEGIN IMMEDIATE")
                for change in changes:
                    op_name = change["op"]
                    if op_name == "key.create":
                        after = change["after"]
                        key_hash = hashlib.sha256(
                            (PLAINTEXT_SENTINEL + "|" + after["id"]).encode()
                        ).hexdigest()
                        conn.execute(
                            "INSERT INTO virtual_keys (id, tenant_id, key_hash, key_prefix, enabled, "
                            "blocked, expires_at, created_at, note, allowed_models, key_alias, user_id, "
                            "organization_id, team_id, project_id, agent_id, is_service_account, metadata, "
                            "default_project_id, default_application_id, default_tool_id) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                after["id"], "t1", key_hash, after["key_prefix"], 1, 0,
                                after["expires_at"], after["created_at"], after["note"], None, "",
                                after["user_id"], after["organization_id"], after["team_id"],
                                after["project_id"], after["agent_id"],
                                1 if after["is_service_account"] else 0, None,
                                after["default_project_id"], after["default_application_id"],
                                after["default_tool_id"],
                            ),
                        )
                        if secret is None:
                            secret = PLAINTEXT_SENTINEL
                    elif op_name == "key.set_expiry":
                        conn.execute(
                            "UPDATE virtual_keys SET expires_at = ? WHERE id = ?",
                            (change["after"]["expires_at"], change["id"]),
                        )
                    elif op_name == "key.revoke":
                        conn.execute(
                            "UPDATE virtual_keys SET enabled = 0 WHERE id = ?", (change["id"],)
                        )
                    elif op_name in ("key.block", "key.unblock"):
                        conn.execute(
                            "UPDATE virtual_keys SET blocked = ? WHERE id = ?",
                            (1 if op_name == "key.block" else 0, change["id"]),
                        )
                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                return (
                    4,
                    {
                        "ok": False,
                        "mode": "apply",
                        "change_id": doc.get("change_id"),
                        "replayed": False,
                        "exit_code": 4,
                        "changes": [],
                        "errors": ["写入失败：" + str(exc)],
                        "reload_required": False,
                    },
                    "exit 4",
                    None,
                )
            finally:
                pass
            self.apply_docs.append(json.loads(json.dumps(doc, ensure_ascii=False)))
            self._insert_audit(self.registry, doc, changes, result="applied")
            return (
                0,
                {
                    "ok": True,
                    "mode": "apply",
                    "change_id": doc.get("change_id"),
                    "replayed": False,
                    "exit_code": 0,
                    "changes": changes,
                    "errors": [],
                    "reload_required": False,
                },
                "exit 0",
                secret,
            )
        finally:
            conn.close()

    def _insert_audit(
        self, registry: Path, doc: dict, changes: list[dict], *, result: str = "applied", detail: str = ""
    ) -> None:
        org_id = None
        for change in changes:
            row = change.get("before") or change.get("after") or {}
            if row.get("organization_id"):
                org_id = row["organization_id"]
        conn = sqlite3.connect(registry)
        conn.execute(
            "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, "
            "ops_json, result, category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                doc["change_id"],
                hashlib.sha256(
                    json.dumps(doc.get("ops"), sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest(),
                _utc(timedelta(0)),
                doc.get("actor"),
                doc.get("source_ip"),
                doc.get("reason"),
                json.dumps(doc.get("ops") or [], ensure_ascii=False),
                result,
                "key",
                org_id or "",
                detail,
                json.dumps(_audit_changes(changes), ensure_ascii=False),
            ),
        )
        conn.commit()
        conn.close()

    # ── 通用助手 ────────────────────────────────────────────────────────────

    def _rotate_ops(
        self,
        old_id: str,
        until: str | None = None,
        *,
        create_overrides: dict | None = None,
        order: str = "create_first",
        include_id: bool = True,
        op_id: str = "k-rot-new",
    ) -> list[dict]:
        until = until or _utc(timedelta(hours=72))
        create: dict = {
            "op": "key.create",
            "id": op_id,
            "user_id": "u-ok",
            "team_id": "tm-a",
            "organization_id": "org-a",
            "project_id": "p-a",
            "application_id": "app-209",
            "tool_id": "tool-209",
            "note": "轮换自 " + old_id,
        }
        if create_overrides:
            create.update(create_overrides)
        set_expiry: dict = {"op": "key.set_expiry", "expires_at": until}
        if include_id:
            set_expiry["id"] = old_id
        if order == "set_expiry_first":
            return [set_expiry, create]
        return [create, set_expiry]

    def _rotate_form(self, target: str, *, grace_hours: str = "72", **overrides) -> dict:
        values: dict = {"id": target, "grace_hours": grace_hours}
        values.update(overrides)
        return {"kind": "key_rotate", "values": values}

    async def _plan(self, ops: list[dict], *, reason: str = "209 测试", form: dict | None = None):
        payload: dict = {"ops": ops, "reason": reason}
        if form is not None:
            payload["form"] = form
        return await self.client.post("/api/change/plan", json=payload)

    async def _reauth(self, change_token: str, password: str = PASSWORD):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": password}
        )

    async def _apply(self, change_token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": change_token}, headers=headers
        )

    async def _plan_and_apply(self, ops: list[dict], *, reason: str = "209 测试", form: dict | None = None):
        planned = await self._plan(ops, reason=reason, form=form)
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body["change_token"]
        self.assertTrue(token, body)
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        applied = await self._apply(token, proof)
        return planned, applied, token, proof

    def _snapshot(self, path: Path | None = None) -> list[tuple]:
        target = path or Path(main.KEYS_DB)
        conn = sqlite3.connect(target)
        try:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)")]
            wanted = [
                column
                for column in (
                    "id", "enabled", "expires_at", "blocked", "user_id", "organization_id",
                    "team_id", "project_id", "agent_id", "default_project_id",
                    "default_application_id", "default_tool_id", "is_service_account", "note",
                )
                if column in cols
            ]
            rows = conn.execute(
                "SELECT " + ", ".join(wanted) + " FROM virtual_keys ORDER BY id"
            ).fetchall()
            return [tuple(row) for row in rows]
        finally:
            conn.close()

    def _row(self, key_id: str, path: Path | None = None) -> dict | None:
        conn = sqlite3.connect(path or Path(main.KEYS_DB))
        try:
            return _row_snapshot(conn, key_id)
        finally:
            conn.close()

    def _rows_from_db(self, path: Path | None = None) -> list[dict]:
        conn = sqlite3.connect(path or Path(main.KEYS_DB))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM virtual_keys ORDER BY id")]
        finally:
            conn.close()

    def _set_key_fields(self, key_id: str, path: Path | None = None, **fields) -> None:
        target = path or Path(main.KEYS_DB)
        assignments = ", ".join(f"{name} = ?" for name in fields)
        conn = sqlite3.connect(target)
        conn.execute(
            f"UPDATE virtual_keys SET {assignments} WHERE id = ?",
            (*fields.values(), key_id),
        )
        conn.commit()
        conn.close()

    def _audit_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM admin_changes ORDER BY ts, rowid")]
        finally:
            conn.close()

    def _write_confirm_events(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT method, detail FROM admin_auth_events WHERE event = 'write_confirmed' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        return [{"method": row["method"], **json.loads(row["detail"] or "{}")} for row in rows]

    def _auth_events(self, event: str) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT method, result, detail FROM admin_auth_events WHERE event = ? ORDER BY id",
                (event,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {"method": row["method"], "result": row["result"], **json.loads(row["detail"] or "{}")}
            for row in rows
        ]

    def _assert_redacted(self, text: str, label: str) -> None:
        self.assertNotIn(PLAINTEXT_SENTINEL, text, label + " 不得出现测试明文")
        self.assertNotIn(HASH_PREFIX, text, label + " 不得出现密钥哈希哨兵")
        self.assertNotIn(PASSWORD, text, label + " 不得出现当前账号口令")

    def _assert_no_applied_audit(self, audit_before: list[dict], label: str) -> None:
        audit = self._audit_rows()
        applied = [row for row in audit[len(audit_before):] if row.get("result") == "applied"]
        self.assertEqual(applied, [], label + " 不得新增成功审计")

    def _assert_zero_change(self, before: list[tuple], audit_before: list[dict], label: str) -> None:
        self.assertEqual(self._snapshot(), before, label + " 数据库零变化")
        self._assert_no_applied_audit(audit_before, label)

    def _assert_status_reject(self, response, detail: str, label: str = "") -> None:
        self.assertEqual(response.status_code, 422, label + " " + response.text)
        self.assertEqual(
            response.json(),
            {"error": "change_document_rejected", "detail": detail, "exit_code": 2},
            label,
        )

    def _assert_out_of_scope_403(self, response, label: str = "", forbidden_echo: tuple[str, ...] = ()) -> None:
        self.assertEqual(response.status_code, 403, label + " " + response.text)
        self.assertEqual(
            response.json(),
            {
                "error": "forbidden",
                "action": "key.write",
                "reason": "out_of_scope",
                "message": OUT_OF_SCOPE_MESSAGE,
            },
            label,
        )
        self.assertIsNone(response.json().get("change_token"))
        self._assert_redacted(response.text, label)
        for needle in forbidden_echo:
            self.assertNotIn(needle, response.text, label + " 不得回显目标标识：" + needle)

    def _expected_tools(self, role: str | None) -> list[str]:
        """按权限矩阵与工具声明真实推导该角色应看到的工具清单（不写死全局总数）。"""
        names: list[str] = []
        full_audit = perm.audit_filter_for(role) is None
        for item in chat_tools.tool_schemas():
            name = item["function"]["name"]
            if not perm.evaluate(role, perm.READ_TOOL_ACTIONS.get(name, "")).allowed:
                continue
            if name == "list_auth_events" and not full_audit:
                continue
            names.append(name)
        for item in chat_write.tool_schemas():
            name = item["function"]["name"]
            kind = name[len("propose_"):] if name.startswith("propose_") else ""
            if name in chat_routes.PROPOSAL_DECISION_TOOLS:
                if perm.evaluate(role, "config.write").allowed or perm.evaluate(role, "price.write").allowed:
                    names.append(name)
                continue
            action = perm.WRITE_KIND_ACTIONS.get(kind)
            if action and perm.evaluate(role, action).allowed:
                if all(
                    perm.evaluate(role, extra).allowed
                    for extra in perm.WRITE_KIND_EXTRA_ACTIONS.get(kind, ())
                ):
                    names.append(name)
        if perm.evaluate(role, "config.write").allowed or perm.evaluate(role, "key.write").allowed:
            names.append("propose_change")
        return names

    # ── AC-1：对话表单预填、两线共用链路、宽限规则、明文与审计 ─────────────────

    async def test_ac1_chat_form_prefill_defaults_custom_params_and_hidden_inheritance(self) -> None:
        before = self._snapshot()
        old = self._row("k-rot-a")
        self.assertIsNotNone(old)
        proposed = chat_write.propose("key_rotate", {"id": "k-rot-a"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "key.rotate")
        prefill = proposed["prefill"]
        self.assertEqual(prefill["id"], "k-rot-a")
        self.assertEqual(prefill["target"], old["key_prefix"] + "…（k-rot-a）")
        self.assertEqual(prefill["expires_at"], old["expires_at"])
        self.assertEqual(prefill["old_expires_at"], old["expires_at"])
        self.assertEqual(prefill["grace_hours"], "72", "对话轮换默认宽限期 72 小时（3 天）")
        self.assertEqual(prefill["project_id"], "p-a")
        self.assertEqual(prefill["application_id"], "app-209")
        self.assertEqual(prefill["tool_id"], "tool-209")
        self.assertEqual(prefill["note"], "轮换自 k-rot-a")
        self.assertEqual(prefill["new_expires_at"], "")
        self.assertEqual(prefill["user_id"], "u-ok")
        self.assertEqual(prefill["team_id"], "tm-a")
        self.assertEqual(prefill["organization_id"], "org-a")
        self.assertEqual(prefill["service_account"], "0")

        fields = {field["name"]: field for field in proposed["form"]["fields"]}
        self.assertEqual(
            set(fields),
            {
                "target", "expires_at", "grace_hours", "project_id",
                "application_id", "tool_id", "note", "new_expires_at",
            },
        )
        self.assertEqual(fields["grace_hours"]["value"], "72")
        self.assertTrue(fields["grace_hours"]["required"])
        self.assertEqual(fields["project_id"]["value"], "p-a")
        self.assertEqual(fields["application_id"]["value"], "app-209")
        self.assertEqual(fields["tool_id"]["value"], "tool-209")
        self.assertEqual(fields["note"]["value"], "轮换自 k-rot-a")
        self.assertEqual(fields["new_expires_at"]["value"], "")
        # 主体（用户/团队/组织/Agent/服务账号）隐藏继承旧密钥，不出现在可编辑字段里。
        for hidden in ("id", "user_id", "team_id", "organization_id", "agent_id", "service_account", "old_expires_at"):
            self.assertNotIn(hidden, fields, "隐藏继承字段不得作为可改输入：" + hidden)
            if prefill.get(hidden) not in (None, ""):
                self.assertIn(hidden, proposed["defaults"], "隐藏继承字段应进 defaults：" + hidden)
        self.assertEqual(proposed["defaults"]["user_id"], "u-ok")
        self.assertEqual(proposed["defaults"]["team_id"], "tm-a")
        self.assertEqual(proposed["defaults"]["organization_id"], "org-a")
        self.assertEqual(proposed["defaults"]["service_account"], "0")
        self.assertEqual(proposed["defaults"]["old_expires_at"], old["expires_at"])
        # Agent 主体与团队服务账号主体同样隐藏继承旧密钥。
        agent_prop = chat_write.propose("key_rotate", {"id": "k-rot-agent"})
        self.assertTrue(agent_prop["ok"], agent_prop)
        self.assertEqual(agent_prop["defaults"].get("agent_id"), "ag-a")
        self.assertNotIn("user_id", agent_prop["defaults"])
        self.assertEqual(agent_prop["prefill"]["agent_id"], "ag-a")
        sa_prop = chat_write.propose("key_rotate", {"id": "k-rot-sa"})
        self.assertTrue(sa_prop["ok"], sa_prop)
        self.assertEqual(sa_prop["defaults"].get("service_account"), "1")
        self.assertEqual(sa_prop["prefill"]["service_account"], "1")
        self.assertNotIn("user_id", sa_prop["defaults"])

        # 自定义参数：宽限期小数、项目（须同团队由网关校验）、应用、工具、备注、新到期。
        new_expires = _utc(timedelta(days=45))
        explicit = chat_write.propose(
            "key_rotate",
            {
                "id": "k-rot-a",
                "grace_hours": 12.5,
                "project_id": "p-a",
                "application_id": "app-209",
                "tool_id": "tool-209",
                "note": "指定备注",
                "new_expires_at": new_expires,
            },
        )
        self.assertTrue(explicit["ok"], explicit)
        self.assertEqual(explicit["prefill"]["grace_hours"], "12.5")
        self.assertEqual(explicit["prefill"]["project_id"], "p-a")
        self.assertEqual(explicit["prefill"]["application_id"], "app-209")
        self.assertEqual(explicit["prefill"]["tool_id"], "tool-209")
        self.assertEqual(explicit["prefill"]["note"], "指定备注")
        self.assertEqual(explicit["prefill"]["new_expires_at"], new_expires)
        explicit_fields = {field["name"]: field for field in explicit["form"]["fields"]}
        self.assertEqual(explicit_fields["grace_hours"]["value"], "12.5")
        self.assertEqual(explicit_fields["note"]["value"], "指定备注")
        self.assertEqual(explicit_fields["new_expires_at"]["value"], new_expires)

        # 可改范围与边界校验（与对话表单校验同源）：宽限期 >0 且 <=8760 允许小数；新到期须晚于当前。
        for valid in ("0.5", "12.5", "8760", "72"):
            errors = chat_validate("key_rotate", {"grace_hours": valid})
            self.assertFalse(
                [item for item in errors if item.get("field") == "grace_hours"],
                f"合法宽限期被拒：{valid} -> {errors}",
            )
        for invalid in ("", "0", "-1", "8761", "abc"):
            errors = chat_validate("key_rotate", {"grace_hours": invalid})
            self.assertTrue(
                [item for item in errors if item.get("field") == "grace_hours"],
                f"非法宽限期未被拒：{invalid}",
            )
        past_errors = chat_validate(
            "key_rotate", {"grace_hours": "72", "new_expires_at": _utc(-timedelta(hours=1))}
        )
        self.assertTrue(any(item.get("field") == "new_expires_at" for item in past_errors), past_errors)
        note_errors = chat_validate("key_rotate", {"grace_hours": "72", "note": "x" * 257})
        self.assertTrue(any(item.get("field") == "note" for item in note_errors), note_errors)
        self.assertEqual(self._snapshot(), before, "预填/校验只读零变化")

    async def test_ac1_chat_line_rotate_preview_cancel_reauth_apply_audit_replay_no_reload(self) -> None:
        old = self._row("k-rot-a")
        old_expiry = old["expires_at"]
        until = _utc(timedelta(hours=12.5))
        new_expires = _utc(timedelta(days=45))
        reason = "对话表单：轮换密钥 %s…（k-rot-a）" % old["key_prefix"]
        ops = self._rotate_ops(
            "k-rot-a",
            until,
            create_overrides={
                "id": "k-209-new-chat",
                "project_id": "p-a",
                "application_id": "app-209",
                "tool_id": "tool-209",
                "note": "指定备注",
                "expires_at": new_expires,
            },
        )
        form = self._rotate_form(
            "k-rot-a",
            grace_hours="12.5",
            project_id="p-a",
            application_id="app-209",
            tool_id="tool-209",
            note="指定备注",
            new_expires_at=new_expires,
        )
        before = self._snapshot()
        audit_before = self._audit_rows()

        planned = await self._plan(ops, reason=reason, form=form)
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "轮换预览")
        body = planned.json()
        report = body["report"]
        self.assertTrue(report["ok"], body)
        self.assertEqual([change["op"] for change in report["changes"]], ["key.create", "key.set_expiry"])
        create_change, expiry_change = report["changes"]
        self.assertEqual(create_change["id"], "k-209-new-chat")
        self.assertIsNone(create_change["before"])
        self.assertEqual(create_change["after"]["user_id"], "u-ok")
        self.assertEqual(create_change["after"]["team_id"], "tm-a")
        self.assertEqual(create_change["after"]["organization_id"], "org-a")
        self.assertEqual(create_change["after"]["project_id"], "p-a")
        self.assertEqual(create_change["after"]["default_project_id"], "p-a")
        self.assertEqual(create_change["after"]["default_application_id"], "app-209")
        self.assertEqual(create_change["after"]["default_tool_id"], "tool-209")
        self.assertEqual(create_change["after"]["note"], "指定备注")
        self.assertEqual(create_change["after"]["expires_at"], _normalize_utc_z(new_expires))
        self.assertNotIn("secret", create_change, "预览不得带明文")
        self.assertEqual(expiry_change["id"], "k-rot-a")
        self.assertEqual(expiry_change["before"]["expires_at"], old_expiry)
        self.assertEqual(expiry_change["after"]["expires_at"], until)
        self.assertIs(report["reload_required"], False, "身份库改动不重载")
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["key.create", "key.set_expiry"])
        self.assertEqual(body["confirm"]["reload"], "不需要重载")
        self.assertTrue(body["impact"]["available"], body["impact"])
        token = body["change_token"]
        self.assertTrue(token)
        self.assertEqual([call["plan_only"] for call in self.run_admin_calls], [True])
        self.assertEqual(self.apply_docs, [])
        # 取消 / 只预览零变化。
        self._assert_zero_change(before, audit_before, "取消")
        self.assertEqual(self._audit_rows(), audit_before)

        # 缺 / 错二次验证零变化。
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self._assert_redacted(missing.text, "缺二次验证")
        self._assert_zero_change(before, audit_before, "缺二次验证")
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self._assert_redacted(wrong.text, "错二次验证")
        self._assert_zero_change(before, audit_before, "错二次验证")

        # 正确二次验证后应用：整单生效、明文只在顶层一次、不重载。
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        self._assert_redacted(issued.text, "二次验证")
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1, "明文只在首次应用出现一次")
        self.assertNotIn(HASH_PREFIX, applied.text)
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(proof, applied.text)
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["secret"], PLAINTEXT_SENTINEL)
        self.assertEqual(result["reload"], {"called": False, "ok": None, "detail": None})
        self.assertEqual(self.reload_calls, [], "轮换不触发网关重载")
        self.record_reload.assert_not_awaited()
        self.assertNotIn("secret", json.dumps(result["report"], ensure_ascii=False))
        self.assertEqual([op["op"] for op in self.apply_docs[-1]["ops"]], ["key.create", "key.set_expiry"])

        old_after = self._row("k-rot-a")
        self.assertEqual(old_after["expires_at"], until, "旧密钥到期为宽限截止")
        for field in (
            "enabled", "blocked", "user_id", "organization_id", "team_id", "project_id",
            "agent_id", "is_service_account", "default_project_id", "default_application_id",
            "default_tool_id", "key_prefix", "note",
        ):
            self.assertEqual(old_after[field], old[field], "轮换不得改动旧密钥字段：" + field)
        new_row = self._row("k-209-new-chat")
        self.assertIsNotNone(new_row)
        self.assertTrue(new_row["enabled"])
        self.assertEqual(new_row["user_id"], "u-ok")
        self.assertEqual(new_row["team_id"], "tm-a")
        self.assertEqual(new_row["organization_id"], "org-a")
        self.assertEqual(new_row["project_id"], "p-a")
        self.assertEqual(new_row["default_project_id"], "p-a")
        self.assertEqual(new_row["default_application_id"], "app-209")
        self.assertEqual(new_row["default_tool_id"], "tool-209")
        self.assertEqual(new_row["note"], "指定备注")
        self.assertEqual(new_row["expires_at"], _normalize_utc_z(new_expires), "新密钥字段与表单一致")

        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        self._assert_redacted(listed.text, "密钥列表")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-209-new-chat"]["status"], "active", "新密钥立即可用")
        self.assertEqual(rows["k-rot-a"]["status"], "active", "旧密钥宽限期内仍可用")
        self.assertEqual(rows["k-rot-a"]["expires_at"], until)

        # 宽限期内可用 / 到点（含恰好相等）不可认证：状态判定与列表同源。
        conn = sqlite3.connect(Path(main.KEYS_DB))
        conn.row_factory = sqlite3.Row
        try:
            maps = main._load_key_status_maps(conn)
        finally:
            conn.close()
        self.assertIsNotNone(maps)
        deadline_unix = int(datetime.fromisoformat(until.replace("Z", "+00:00")).timestamp())
        old_status_row = {**old, "enabled": True, "blocked": False, "expires_at": until}
        self.assertEqual(
            key_status_mod._new_model_key_status(old_status_row, maps, deadline_unix - 1), "active"
        )
        self.assertEqual(
            key_status_mod._new_model_key_status(old_status_row, maps, deadline_unix), "expired"
        )
        self._set_key_fields("k-rot-a", expires_at=_utc(-timedelta(seconds=5)))
        listed_expired = await self.client.get("/api/keys")
        expired_rows = {row["id"]: row for row in listed_expired.json()["keys"]}
        self.assertEqual(expired_rows["k-rot-a"]["status"], "expired", "宽限到点后不可用")
        self._set_key_fields("k-rot-a", expires_at=until)

        # 对话日志与导出含密钥结果时脱敏，无明文与哈希。
        chat_logs.record_turn(
            self.admin,
            conversation_id="conv-209",
            account_id=self.root_id,
            role="platform_admin",
            user_message="轮换密钥 k-rot-a",
            answer="已轮换并签发新密钥",
            tool_calls=[
                {
                    "name": "key_rotate_result",
                    "ok": True,
                    "result": {"secret": PLAINTEXT_SENTINEL, "key_prefix": "agw-new"},
                }
            ],
            diagnostics=[],
            model="test-model",
            status="ok",
        )
        for path in (
            "/api/keys",
            "/api/keys/k-209-new-chat",
            "/api/changes?limit=50",
            "/api/keys/k-rot-a",
            "/api/chat/logs",
            "/api/chat/logs/export",
        ):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, (path, response.text))
            self._assert_redacted(response.text, path)
        export = await self.client.get("/api/chat/logs/export")
        self.assertIn("[已脱敏]", export.text, "日志导出应对密钥结果脱敏")

        # 审计：分类 key、两条改前改后、无明文/哈希/口令；页面与对话 reason 标题按现状。
        audit = self._audit_rows()
        self.assertEqual(len(audit), len(audit_before) + 1)
        entry = audit[-1]
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["category"], "key")
        self.assertEqual(entry["change_id"], result["change_id"])
        self.assertEqual(entry["reason"], reason)
        self.assertEqual(
            [op["op"] for op in json.loads(entry["ops_json"])], ["key.create", "key.set_expiry"]
        )
        audited_changes = json.loads(entry["changes_json"])
        self.assertEqual([item["op"] for item in audited_changes], ["key.create", "key.set_expiry"])
        self.assertEqual(audited_changes[0]["id"], "k-209-new-chat")
        self.assertEqual(audited_changes[1]["id"], "k-rot-a")
        self.assertEqual(audited_changes[1]["diff"]["expires_at"], [old_expiry, until])
        audit_text = json.dumps(audit, ensure_ascii=False)
        self._assert_redacted(audit_text, "审计")
        self.assertNotIn("secret", audit_text)
        events = self._write_confirm_events()
        self.assertTrue(any(item.get("execution_ref") == result["change_id"] for item in events))
        changes_api = await self.client.get("/api/changes", params={"category": "key"})
        self.assertEqual(changes_api.status_code, 200, changes_api.text)
        self._assert_redacted(changes_api.text, "变更记录")
        self.assertTrue(
            any(row.get("change_id") == result["change_id"] for row in changes_api.json()["changes"])
        )

        # 同令牌重放：422 change_token_used，不重发明文、不再改库、不增审计。
        snapshot_after = self._snapshot()
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(replay.json()["error"], "change_token_used")
        self._assert_redacted(replay.text, "重放响应")
        self.assertEqual(self._snapshot(), snapshot_after, "重放不得再改数据")
        self.assertEqual(len(self._audit_rows()), len(audit), "重放不增审计")
        self.assertEqual(len(self.apply_docs), 1, "重放不得二次调用网关应用")

    async def test_ac1_page_line_rotate_never_expires_and_original_earlier_not_extended(self) -> None:
        # 页面线：只改宽限期/备注/新到期；项目、应用、工具与主体继承旧密钥；永不过期 → 设宽限截止。
        old_null = self._row("k-rot-null")
        self.assertIsNone(old_null["expires_at"])
        until_null = _utc(timedelta(hours=72))
        page_reason = "轮换密钥 %s…（k-rot-null）" % old_null["key_prefix"]
        ops_null = self._rotate_ops(
            "k-rot-null",
            until_null,
            create_overrides={"id": "k-209-new-page", "note": "轮换自 k-rot-null"},
        )
        planned, applied, token, proof = await self._plan_and_apply(
            ops_null, reason=page_reason
        )
        self.assertEqual(planned.json()["confirm"]["reload"], "不需要重载")
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1)
        self.assertEqual(self._row("k-rot-null")["expires_at"], until_null, "永不过期密钥设宽限截止")
        self.assertEqual(self._row("k-209-new-page")["default_project_id"], "p-a")
        self.assertEqual(self._row("k-209-new-page")["default_application_id"], "app-209")
        self.assertEqual(self._row("k-209-new-page")["default_tool_id"], "tool-209")
        self.assertEqual(self._row("k-209-new-page")["user_id"], "u-ok")
        self.assertEqual(self._row("k-209-new-page")["team_id"], "tm-a")
        self.assertEqual(self._row("k-209-new-page")["organization_id"], "org-a")
        self.assertIsNone(self._row("k-209-new-page")["expires_at"], "新密钥留空到期 = 永不过期")
        audit_entry = self._audit_rows()[-1]
        self.assertEqual(audit_entry["category"], "key")
        self.assertEqual(audit_entry["reason"], page_reason, "页面线 reason 取页面确认卡标题")
        null_changes = json.loads(audit_entry["changes_json"])
        self.assertEqual(null_changes[1]["diff"], {"expires_at": [None, until_null]})
        self.assertEqual(self.reload_calls, [])

        # 原到期早于宽限期：保持原到期，不延长（预览前后同值、审计无到期 diff）。
        old_short = self._row("k-rot-short")
        short_expiry = old_short["expires_at"]
        ops_short = self._rotate_ops(
            "k-rot-short",
            short_expiry,
            create_overrides={"id": "k-209-new-short", "note": "轮换自 k-rot-short"},
        )
        preview = await self._plan(ops_short, reason="轮换密钥 k-rot-short")
        self.assertEqual(preview.status_code, 200, preview.text)
        change = preview.json()["report"]["changes"][1]
        self.assertEqual(change["op"], "key.set_expiry")
        self.assertEqual(change["before"]["expires_at"], short_expiry)
        self.assertEqual(change["after"]["expires_at"], short_expiry, "原到期更早保持原到期，不延长")
        _, applied_short, _, _ = await self._plan_and_apply(ops_short, reason="轮换密钥 k-rot-short")
        self.assertEqual(applied_short.status_code, 200, applied_short.text)
        self.assertEqual(self._row("k-rot-short")["expires_at"], short_expiry, "原到期不被延长")
        short_audit = self._audit_rows()[-1]
        short_changes = json.loads(short_audit["changes_json"])
        self.assertEqual([item["op"] for item in short_changes], ["key.create", "key.set_expiry"])
        self.assertEqual(short_changes[1]["diff"], {}, "同值到期不延长")
        self.assertEqual(self.reload_calls, [])

    # ── 历史守卫（基线即通过，做临时变异验证）────────────────────────────────

    async def test_guard_role_matrix_tools_entries_and_forms_permissions(self) -> None:
        # 权限矩阵口径不变。
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_rotate"], "key.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_create"], "key.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_set_expiry"], "key.write")
        self.assertEqual(perm.action_for_op("key.create"), "key.write")
        self.assertEqual(perm.action_for_op("key.set_expiry"), "key.write")
        self.assertIn("key.create", main.SENSITIVE_CHANGE_OPS)
        self.assertIn("key.set_expiry", main.SENSITIVE_CHANGE_OPS)
        self.assertEqual(perm.MATRIX_ZH["chat.use"]["platform_admin"], "允许")
        for role in ("ops", "cost_admin", "internal_readonly"):
            self.assertEqual(perm.MATRIX_ZH["chat.use"][role], "允许")
        for role in ("internal_member", "org_admin", "org_member"):
            self.assertEqual(perm.MATRIX_ZH["chat.use"][role], "禁止")
        self.assertEqual(perm.MATRIX_ZH["key.write"]["platform_admin"], "允许")
        for role in ("ops", "cost_admin", "internal_readonly", "internal_member"):
            self.assertEqual(perm.MATRIX_ZH["key.write"][role], "禁止")
        for role in ("org_admin", "org_member"):
            self.assertEqual(perm.MATRIX_ZH["key.write"][role], "仅绑定范围")

        before = self._snapshot()
        audit_before = self._audit_rows()
        run_before = len(self.run_admin_calls)

        # 平台超管：有对话入口与 propose_key_rotate，工具清单与矩阵动态推导一致，无批量轮换工具。
        self._as(self.root_id, "root", "internal")
        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.status_code, 200, info.text)
        tools = info.json()["tools"]
        self.assertEqual(tools, self._expected_tools("platform_admin"))
        self.assertIn("propose_key_rotate", tools)
        self.assertEqual(
            [name for name in tools if "rotate" in name],
            ["propose_key_rotate"],
            "不得新增批量轮换或其它轮换工具",
        )
        self.assertFalse(any("batch" in name or "bulk" in name for name in tools))
        called = chat_routes.run_tool(
            "propose_key_rotate", {"id": "k-rot-a"}, role="platform_admin", account_id=self.root_id
        )
        self.assertTrue(called.get("ok"), called)
        self.assertEqual(called["prefill"]["grace_hours"], "72")
        form_spec = await self.client.get("/api/forms/key_rotate")
        self.assertEqual(form_spec.status_code, 200, form_spec.text)
        valid_form = await self.client.post(
            "/api/forms/validate",
            json={"kind": "key_rotate", "values": {"id": "k-rot-a", "grace_hours": "72"}},
        )
        self.assertEqual(valid_form.status_code, 200, valid_form.text)
        self.assertTrue(valid_form.json().get("ok"))
        invalid_form = await self.client.post(
            "/api/forms/validate",
            json={"kind": "key_rotate", "values": {"id": "k-rot-a", "grace_hours": "0"}},
        )
        self.assertEqual(invalid_form.status_code, 422, invalid_form.text)
        self.assertEqual(invalid_form.json().get("error"), "form_validation_failed")
        self._assert_zero_change(before, audit_before, "平台超管表单只读")

        # 有 chat.use 无 key.write：运维 / 成本管理员 / 内部只读。
        for account_id, login in (
            (self.ops_id, "ops209"),
            (self.cost_id, "cost209"),
            (self.readonly_id, "readonly209"),
        ):
            with self.subTest(role=login):
                self._as(account_id, login, "internal")
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 200, (login, info.text))
                tools = info.json()["tools"]
                self.assertEqual(tools, self._expected_tools(self._role_of(account_id)))
                self.assertNotIn("propose_key_rotate", tools, "无密钥写权限不得下发轮换工具")
                denied_tool = chat_routes.run_tool(
                    "propose_key_rotate", {"id": "k-rot-a"}, role="ops" if account_id == self.ops_id else ("cost_admin" if account_id == self.cost_id else "internal_readonly"), account_id=account_id
                )
                self.assertFalse(denied_tool.get("ok"), denied_tool)
                self.assertIn("权限", denied_tool.get("error", ""))
                for method, path in (("GET", "/api/forms/key_rotate"),):
                    response = await self.client.request(method, path)
                    self.assertEqual(response.status_code, 403, (login, response.text))
                    self.assertEqual(response.json().get("error"), "forbidden")
                    self.assertEqual(response.json().get("action"), "key.write")
                response = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "key_rotate", "values": {"id": "k-rot-a", "grace_hours": "72"}},
                )
                self.assertEqual(response.status_code, 403, (login, response.text))
                self.assertEqual(response.json().get("action"), "key.write")
                denied = await self._plan(self._rotate_ops("k-rot-a"))
                self.assertEqual(denied.status_code, 403, (login, denied.text))
                body = denied.json()
                self.assertEqual(body.get("error"), "forbidden")
                self.assertEqual(body.get("action"), "key.write")
                self.assertEqual(body.get("reason"), "forbidden")
                self.assertIsNone(body.get("change_token"))
                self._assert_redacted(denied.text, login)
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.run_admin_calls), run_before, "矩阵拒绝不调用网关")
        self._assert_zero_change(before, audit_before, "无写权限角色")

        # 内部成员与无绑定账号：无对话入口、无写权限，直接提交矩阵先拒。
        for account_id, login, kind, expected_reason in (
            (self.intmember_id, "intmember209", "internal", "forbidden"),
            (self.nobind_id, "nobind209", "external", "no_binding"),
        ):
            with self.subTest(role=login):
                self._as(account_id, login, kind)
                for method, path, payload in (
                    ("GET", "/api/chat/info", None),
                    ("POST", "/api/chat", {"message": "你好"}),
                    ("GET", "/api/chat/logs", None),
                    ("GET", "/api/forms/key_rotate", None),
                ):
                    if payload is None:
                        response = await self.client.request(method, path)
                    else:
                        response = await self.client.request(method, path, json=payload)
                    self.assertIn(response.status_code, (403,), (login, path, response.text))
                    self.assertEqual(response.json().get("error"), "forbidden", (login, path))
                denied = await self._plan(self._rotate_ops("k-rot-a"))
                self.assertEqual(denied.status_code, 403, (login, denied.text))
                body = denied.json()
                self.assertEqual(body.get("error"), "forbidden")
                self.assertEqual(body.get("action"), "key.write")
                self.assertEqual(body.get("reason"), expected_reason)
                self.assertIsNone(body.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.run_admin_calls), run_before)
        self._assert_zero_change(before, audit_before, "内部成员/无绑定账号")

        # 绑定组织管理员 / 绑定组织成员：无 chat.use；有 key.write（仅绑定范围）；表单接口按 key.write 判权。
        for account_id, login, target in (
            (self.orgadmin_id, "orgadmin209", "k-rot-a"),
            (self.orgmember_id, "orgmember209", "k-rot-team"),
        ):
            with self.subTest(role=login):
                self._as(account_id, login, "external")
                for method, path, payload in (
                    ("GET", "/api/chat/info", None),
                    ("POST", "/api/chat", {"message": "你好"}),
                    ("GET", "/api/chat/logs", None),
                ):
                    if payload is None:
                        response = await self.client.request(method, path)
                    else:
                        response = await self.client.request(method, path, json=payload)
                    self.assertEqual(response.status_code, 403, (login, path, response.text))
                    self.assertEqual(response.json().get("error"), "forbidden")
                    self.assertEqual(response.json().get("action"), "chat.use")
                denied_tool = chat_routes.run_tool(
                    "propose_key_rotate",
                    {"id": target},
                    role=self._role_of(account_id),
                    account_id=account_id,
                )
                self.assertFalse(denied_tool.get("ok"), denied_tool)
                self.assertIn("权限", denied_tool.get("error", ""))
                form_spec = await self.client.get("/api/forms/key_rotate")
                self.assertEqual(form_spec.status_code, 200, (login, form_spec.text))
                planned = await self._plan(self._rotate_ops(target))
                self.assertEqual(planned.status_code, 200, (login, planned.text))
                self.assertTrue(planned.json().get("change_token"), "绑定范围内可出计划")
        # 只预览未应用：零变化；清空计划表。
        main._plans.clear()
        self._assert_zero_change(before, audit_before, "绑定角色范围内预览")
        self.assertEqual(self.apply_docs, [])

        # 应用阶段矩阵先于前置：平台超管出计划后，运维替交被拒 403，零变化。
        self._as(self.root_id, "root", "internal")
        root_plan = await self._plan(self._rotate_ops("k-rot-a"))
        self.assertEqual(root_plan.status_code, 200, root_plan.text)
        token = root_plan.json()["change_token"]
        self._set_key_fields("k-rot-a", enabled=0)
        try:
            self._as(self.ops_id, "ops209", "internal")
            denied_apply = await self._apply(token)
            self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
            body = denied_apply.json()
            self.assertEqual(body.get("error"), "forbidden")
            self.assertEqual(body.get("action"), "key.write")
            self.assertEqual(body.get("reason"), "forbidden")
            self.assertEqual(self.apply_docs, [])
        finally:
            self._set_key_fields("k-rot-a", enabled=1)
            main._plans.clear()

    async def test_guard_reauth_missing_wrong_expired_consumed_scope_mismatch_zero_change(self) -> None:
        before = self._snapshot()
        audit_before = self._audit_rows()
        plan_a = await self._plan(self._rotate_ops("k-rot-a"), reason="AC-2 二次验证 A")
        self.assertEqual(plan_a.status_code, 200, plan_a.text)
        token_a = plan_a.json()["change_token"]
        plan_b = await self._plan(self._rotate_ops("k-rot-null"), reason="AC-2 二次验证 B")
        self.assertEqual(plan_b.status_code, 200, plan_b.text)
        token_b = plan_b.json()["change_token"]
        self.assertTrue(token_a and token_b)
        failed_before = len(self._auth_events("reauth_failed"))

        # 取消 / 只预览零变化。
        self._assert_zero_change(before, audit_before, "取消")

        # 缺二次验证：403 reauth_required，列出两条敏感操作。
        missing = await self._apply(token_a)
        self.assertEqual(missing.status_code, 403, missing.text)
        body = missing.json()
        self.assertEqual(body.get("error"), "reauth_required")
        self.assertEqual(body.get("ops"), ["key.create", "key.set_expiry"])
        self._assert_zero_change(before, audit_before, "缺二次验证")

        # 错密码：401 invalid_credentials，只新增既有 reauth_failed 事件。
        wrong = await self._reauth(token_a, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json().get("error"), "invalid_credentials")
        events = self._auth_events("reauth_failed")
        self.assertEqual(len(events), failed_before + 1)
        self.assertEqual(events[-1].get("reason"), "invalid_credentials")
        self._assert_zero_change(before, audit_before, "错二次验证")

        # 伪造凭证：403 reauth_invalid。
        forged = await self._apply(token_a, "forged-209-proof")
        self.assertEqual(forged.status_code, 403, forged.text)
        self.assertEqual(forged.json().get("error"), "reauth_invalid")
        self._assert_zero_change(before, audit_before, "伪造二次验证")

        # 过期二次验证：库内 expires_at 改到过去。
        issued = await self._reauth(token_a)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof_expired = issued.json()["reauth_token"]
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "UPDATE admin_reauth_tokens SET expires_at = 0 WHERE token_hash = ?",
            (hashlib.sha256(proof_expired.encode()).hexdigest(),),
        )
        conn.commit()
        conn.close()
        expired = await self._apply(token_a, proof_expired)
        self.assertEqual(expired.status_code, 403, expired.text)
        self.assertEqual(expired.json().get("error"), "reauth_expired")
        self._assert_zero_change(before, audit_before, "过期二次验证")

        # 已用二次验证：核销后再次提交。
        issued2 = await self._reauth(token_a)
        self.assertEqual(issued2.status_code, 200, issued2.text)
        proof_consumed = issued2.json()["reauth_token"]
        ok, reason = self.store.consume_reauth_token(
            proof_consumed,
            self.root_id,
            "sess-209",
            main.REAUTH_SCOPE,
            main._change_context(token_a),
        )
        self.assertTrue(ok, reason)
        consumed = await self._apply(token_a, proof_consumed)
        self.assertEqual(consumed.status_code, 403, consumed.text)
        self.assertEqual(consumed.json().get("error"), "reauth_consumed")
        self._assert_zero_change(before, audit_before, "已用二次验证")

        # 计划不匹配：用 token_b 的凭证提交 token_a。
        issued_b = await self._reauth(token_b)
        self.assertEqual(issued_b.status_code, 200, issued_b.text)
        proof_b = issued_b.json()["reauth_token"]
        mismatch = await self._apply(token_a, proof_b)
        self.assertEqual(mismatch.status_code, 403, mismatch.text)
        self.assertEqual(mismatch.json().get("error"), "reauth_scope_mismatch")
        self._assert_zero_change(before, audit_before, "计划不匹配二次验证")
        self._assert_redacted(mismatch.text, "计划不匹配")
        self.assertEqual(self.apply_docs, [])
        self.assertEqual(self._write_confirm_events(), [])

    async def test_guard_single_set_expiry_create_and_batch_revoke_unaffected(self) -> None:
        # 单条 key.set_expiry（#210）不进入轮换前置：非 active 仍按既有口径改期/清空。
        future = _utc(timedelta(days=30))
        for key_id, expires in (
            ("k-revoked", future),
            ("k-blocked", None),
            ("k-rot-a", _utc(timedelta(hours=20000))),
        ):
            with self.subTest(single_set_expiry=key_id):
                ops = [{"op": "key.set_expiry", "id": key_id, "expires_at": expires}]
                planned = await self._plan(ops, reason="单条改期 " + key_id)
                self.assertEqual(planned.status_code, 200, planned.text)
                body = planned.json()
                self.assertTrue(body["report"]["ok"], body)
                self.assertEqual([c["op"] for c in body["report"]["changes"]], ["key.set_expiry"])
                self.assertTrue(body["change_token"])
                issued = await self._reauth(body["change_token"])
                self.assertEqual(issued.status_code, 200, issued.text)
                applied = await self._apply(body["change_token"], issued.json()["reauth_token"])
                self.assertEqual(applied.status_code, 200, applied.text)
                self.assertNotIn("secret", applied.json())
                expected = _normalize_utc_z(expires) if expires else None
                self.assertEqual(self._row(key_id)["expires_at"], expected)
        self.assertEqual(self._row("k-revoked")["enabled"], False)
        self.assertEqual(self._row("k-blocked")["blocked"], True)
        self.assertEqual(self.reload_calls, [])

        # 单条 key.create 不进入轮换前置。
        create = {
            "op": "key.create",
            "id": "k-209-single-create",
            "user_id": "u-ok",
            "team_id": "tm-a",
            "organization_id": "org-a",
            "project_id": "p-a",
            "note": "单签",
        }
        planned = await self._plan([create], reason="单条签发")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertEqual([c["op"] for c in body["report"]["changes"]], ["key.create"])
        issued = await self._reauth(body["change_token"])
        applied = await self._apply(body["change_token"], issued.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1)
        self.assertEqual(self._row("k-209-single-create")["note"], "单签")

        # 批量吊销（#251）不含 key.create，不受轮换前置影响。
        batch_ops = [{"op": "key.revoke", "id": "k-batch-1"}, {"op": "key.revoke", "id": "k-batch-2"}]
        planned = await self._plan(batch_ops, reason="批量吊销回归")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertEqual([c["op"] for c in body["report"]["changes"]], ["key.revoke", "key.revoke"])
        self.assertEqual(body["reauth"]["ops"], ["key.revoke"])
        issued = await self._reauth(body["change_token"])
        applied = await self._apply(body["change_token"], issued.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertNotIn("secret", applied.json())
        self.assertFalse(self._row("k-batch-1")["enabled"])
        self.assertFalse(self._row("k-batch-2")["enabled"])
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-batch-1"]["status"], "revoked")
        self.assertEqual(rows["k-batch-2"]["status"], "revoked")
        audit_entry = self._audit_rows()[-1]
        self.assertEqual(audit_entry["category"], "key")
        self.assertEqual(audit_entry["result"], "applied")
        self.assertEqual(self.reload_calls, [])

    async def test_guard_gateway_invalid_new_key_whole_order_zero_change_and_rejected_audit(self) -> None:
        before = self._snapshot()
        audit_before = self._audit_rows()
        cases = [
            ("project_id", "p-other-team", ("项目 p-other-team", "不属于团队")),
            ("application_id", "app-ghost", ("默认应用 app-ghost", "不存在")),
            ("tool_id", "tool-off", ("默认工具 tool-off", "已停用")),
        ]
        for field, value, needles in cases:
            with self.subTest(field=field):
                ops = self._rotate_ops("k-rot-a", create_overrides={field: value})
                plan = await self._plan(ops, reason="网关拒绝 " + field)
                self.assertEqual(plan.status_code, 200, plan.text)
                body = plan.json()
                self.assertEqual(body.get("exit_code"), 2, body)
                self.assertIs(body["report"]["ok"], False)
                errors_text = "；".join(str(item) for item in body["report"].get("errors", []))
                for needle in needles:
                    self.assertIn(needle, errors_text, errors_text)
                self.assertIsNone(body.get("change_token"))
                self.assertEqual(main._plans, {})
                self._assert_redacted(plan.text, "网关拒绝预览")
        self._assert_zero_change(before, audit_before, "网关层预览拒绝")
        self.assertEqual(self.apply_docs, [])

        # 计划通过后应用时旧归属/引用失效：网关整单拒绝，写 rejected 审计、无成功审计、零变化。
        ops = self._rotate_ops("k-rot-a", create_overrides={"id": "k-209-new-apply-reject"})
        plan = await self._plan(ops, reason="应用时网关拒绝")
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        conn = sqlite3.connect(Path(main.KEYS_DB))
        conn.execute("UPDATE dictionary_entries SET enabled = 0 WHERE kind = 'application' AND id = 'app-209'")
        conn.commit()
        conn.close()
        snapshot_before_apply = self._snapshot()
        audit_before_apply = self._audit_rows()
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 422, applied.text)
        body = applied.json()
        self.assertEqual(body.get("exit_code"), 2, body)
        self.assertIs(body["report"]["ok"], False)
        errors_text = "；".join(str(item) for item in body["report"].get("errors", []))
        self.assertIn("默认应用 app-209", errors_text)
        self.assertIn("已停用", errors_text)
        self.assertNotIn("secret", body)
        self._assert_redacted(applied.text, "应用时网关拒绝")
        self.assertEqual(self._snapshot(), snapshot_before_apply, "网关拒绝整单零变化")
        audit_after = self._audit_rows()
        new_rows = audit_after[len(audit_before_apply):]
        self.assertTrue(new_rows, "网关拒绝应用应按既有口径写 rejected 审计")
        self.assertTrue(all(row["result"] == "rejected" for row in new_rows), new_rows)
        self.assertTrue(all(row["category"] == "key" for row in new_rows), new_rows)
        self.assertTrue(all(row["changes_json"] == "[]" for row in new_rows), new_rows)
        self.assertEqual(
            [row for row in audit_after if row["result"] == "applied"][len(audit_before):], []
        )
        self._assert_redacted(json.dumps(audit_after, ensure_ascii=False), "拒绝审计")

    async def test_guard_legacy_gate_and_old_model_paths(self) -> None:
        # 缺 virtual_keys.expires_at 列：跳过状态与到期上界，交既有计划门禁与网关缺列拒绝。
        with mock.patch.object(main, "KEYS_DB", str(self.keys_legacy)):
            before_legacy = self._snapshot(self.keys_legacy)
            audit_before = self._audit_rows()
            self.gateway_sees_expiry = False
            run_before = len(self.run_admin_calls)
            not_seen = await self._plan(self._rotate_ops("k-legacy-revoked"))
            self.assertEqual(not_seen.status_code, 422, not_seen.text)
            body = not_seen.json()
            self.assertEqual(body.get("error"), "expiry_column_not_seen_by_gateway")
            detail = str(body.get("detail") or "")
            self.assertIn("expires_at", detail)
            self.assertIn("不会生效", detail)
            self.assertIn("重启网关", detail)
            self.assertIsNone(body.get("change_token"))
            self.assertEqual(main._plans, {})
            self.assertEqual(len(self.run_admin_calls), run_before, "未识别到期能力不得调用网关")
            self._assert_zero_change(before_legacy, audit_before, "缺到期列门禁")
            self.gateway_sees_expiry = True
            legacy = await self._plan(self._rotate_ops("k-legacy-revoked"))
            self.assertEqual(legacy.status_code, 200, legacy.text)
            legacy_body = legacy.json()
            self.assertEqual(legacy_body.get("exit_code"), 2, legacy_body)
            self.assertIs(legacy_body["report"]["ok"], False)
            errors = "；".join(str(item) for item in legacy_body["report"].get("errors", []))
            self.assertIn("virtual_keys.expires_at", errors)
            self.assertIsNone(legacy_body.get("change_token"))
            self.assertEqual(main._plans, {})
            self._assert_zero_change(before_legacy, audit_before, "缺到期列网关拒绝")

        # 旧身份模型：绑定角色沿用 503 identity_model_not_ready；平台超管跳过状态与上界交网关拒绝。
        with mock.patch.object(main, "KEYS_DB", str(self.keys_old_model)):
            before_old = self._snapshot(self.keys_old_model)
            audit_before = self._audit_rows()
            # until 故意晚于旧原到期（证明平台超管跳过状态与到期上界）。
            until = _utc(timedelta(hours=72))
            self.assertGreater(
                datetime.fromisoformat(until.replace("Z", "+00:00")),
                datetime.fromisoformat(self.old_model_expires.replace("Z", "+00:00")),
            )
            self._as(self.orgadmin_id, "orgadmin209", "external")
            run_before = len(self.run_admin_calls)
            bound_plan = await self._plan(self._rotate_ops("k-old-model", until))
            self.assertEqual(bound_plan.status_code, 503, bound_plan.text)
            bound_body = bound_plan.json()
            self.assertEqual(bound_body.get("error"), "identity_model_not_ready")
            self.assertIn("admin migrate", str(bound_body.get("detail") or ""))
            self.assertIsNone(bound_body.get("change_token"))
            self.assertEqual(len(self.run_admin_calls), run_before, "旧模型绑定角色拒绝不调用网关")
            self._assert_zero_change(before_old, audit_before, "旧模型绑定角色")

            self._as(self.root_id, "root", "internal")
            platform_plan = await self._plan(self._rotate_ops("k-old-model", until))
            self.assertEqual(platform_plan.status_code, 200, platform_plan.text)
            platform_body = platform_plan.json()
            self.assertEqual(platform_body.get("exit_code"), 2, platform_body)
            self.assertIs(platform_body["report"]["ok"], False)
            errors = "；".join(str(item) for item in platform_body["report"].get("errors", []))
            self.assertTrue(
                any(word in errors for word in ("迁移", "migrate", "新身份模型")), errors
            )
            self.assertIsNone(platform_body.get("change_token"))
            self.assertEqual(main._plans, {})
            self._assert_zero_change(before_old, audit_before, "旧模型平台超管网关拒绝")

    async def test_guard_apply_stage_does_not_recheck_lower_bound(self) -> None:
        # 下限只在出表单/既有提交校验把关；应用阶段（小宽限期在计划有效期内到点）不得误拒。
        target_unix = int(time.time()) + 3
        target = datetime.fromtimestamp(target_unix, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ops = self._rotate_ops("k-rot-null", target, create_overrides={"id": "k-209-new-lower"})
        plan = await self._plan(ops, reason="小宽限期到点后应用")
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        wait = target_unix + 0.6 - time.time()
        if wait > 0:
            time.sleep(wait)
        self.assertGreater(time.time(), target_unix + 0.5, "计划后目标时刻已过")
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1)
        self.assertEqual(self._row("k-rot-null")["expires_at"], target)
        self.assertEqual(self._row("k-209-new-lower")["enabled"], True)

    # ── AC-2：绑定范围/平台超管目标统一 403、前置顺序、应用先于二次验证核销 ─────

    async def test_ac2_bound_roles_out_of_scope_vs_missing_unified_403_same_response_zero_change(self) -> None:
        before = self._snapshot()
        audit_before = self._audit_rows()
        events_before = len(self._write_confirm_events())
        run_before = len(self.run_admin_calls)

        # 绑定组织管理员（org-a）：范围外（org-b 活跃密钥）与不存在目标同 403 同文案，零变化。
        self._as(self.orgadmin_id, "orgadmin209", "external")
        until = _utc(timedelta(hours=72))
        cross = await self._plan(self._rotate_ops("k-org-b-only", until))
        self._assert_out_of_scope_403(
            cross, "org_admin 范围外", forbidden_echo=("k-org-b-only", "org-b", "u-b", "tm-b", "p-b")
        )
        missing = await self._plan(self._rotate_ops("k-missing", until))
        self._assert_out_of_scope_403(missing, "org_admin 不存在", forbidden_echo=("k-missing",))
        self.assertEqual(cross.json(), missing.json(), "范围外与不存在必须同响应同文案")
        empty_id = await self._plan(self._rotate_ops("", until))
        self._assert_out_of_scope_403(empty_id, "org_admin 空编号")
        no_id = await self._plan(self._rotate_ops("k-rot-a", until, include_id=False))
        self._assert_out_of_scope_403(no_id, "org_admin 缺编号")
        # 前置先于范围守卫：旧密钥与签发目标都越界时仍回统一文案，而不是范围守卫的既有文案。
        both = await self._plan(
            self._rotate_ops(
                "k-org-b-only",
                until,
                create_overrides={"team_id": "tm-other-org", "organization_id": "org-b", "project_id": "p-b"},
            )
        )
        self._assert_out_of_scope_403(both, "org_admin 越界组合", forbidden_echo=("只能操作", "只能签发"))
        # 对话表单线同 403 同响应。
        chat_cross = await self._plan(
            self._rotate_ops("k-org-b-only", until), form=self._rotate_form("k-org-b-only")
        )
        self.assertEqual(chat_cross.json(), cross.json(), "对话线与页面线范围拒绝同响应")
        self._assert_out_of_scope_403(chat_cross, "org_admin 对话线")
        # 范围外单条 key.set_expiry 不进入轮换前置，保留既有范围拒绝文案。
        single_cross = await self._plan(
            [{"op": "key.set_expiry", "id": "k-org-b-only", "expires_at": until}]
        )
        self.assertEqual(single_cross.status_code, 403, single_cross.text)
        self.assertEqual(single_cross.json().get("reason"), "out_of_scope")
        self.assertEqual(single_cross.json().get("message"), "只能操作所属组织或本团队的密钥。")

        # 绑定组织成员（团队管理员 tm-a）：仅 tm-a 范围；非管理团队与不存在同 403 同文案；范围内可预览。
        self._as(self.orgmember_id, "orgmember209", "external")
        other_team = await self._plan(self._rotate_ops("k-a-other-team", until))
        self._assert_out_of_scope_403(
            other_team, "org_member 非管理团队", forbidden_echo=("k-a-other-team", "tm-a2")
        )
        other_org = await self._plan(self._rotate_ops("k-org-b-only", until))
        self._assert_out_of_scope_403(other_org, "org_member 跨组织", forbidden_echo=("k-org-b-only", "org-b"))
        missing_member = await self._plan(self._rotate_ops("k-missing", until))
        self._assert_out_of_scope_403(missing_member, "org_member 不存在", forbidden_echo=("k-missing",))
        self.assertEqual(other_team.json(), missing_member.json(), "非管理团队与不存在同响应")
        in_scope = await self._plan(self._rotate_ops("k-rot-team", until))
        self.assertEqual(in_scope.status_code, 200, in_scope.text)
        self.assertTrue(in_scope.json().get("change_token"), "范围内可出计划")
        main._plans.clear()

        self.assertEqual(
            len(self.run_admin_calls), run_before + 1, "仅范围内合法预览进入网关计划一次，范围拒绝不得调用网关"
        )
        in_scope_gateway_call = self.run_admin_calls[run_before]
        self.assertIs(in_scope_gateway_call["plan_only"], True, "范围内预览只走网关只读计划")
        self.assertIn(
            ("key.set_expiry", "k-rot-team"),
            [(op.get("op"), op.get("id")) for op in in_scope_gateway_call["doc"].get("ops", [])],
            "新增网关调用只对应范围内旧密钥的合法预览",
        )
        self.assertEqual(len(self._write_confirm_events()), events_before)
        self._assert_zero_change(before, audit_before, "范围/不存在拒绝")

    async def test_ac2_platform_admin_missing_and_invalid_target_unified_403_zero_change(self) -> None:
        before = self._snapshot()
        audit_before = self._audit_rows()
        run_before = len(self.run_admin_calls)
        until = _utc(timedelta(hours=72))
        self._as(self.root_id, "root", "internal")
        responses = []
        for label, ops in (
            ("不存在", self._rotate_ops("k-missing", until)),
            ("空编号", self._rotate_ops("", until)),
            ("缺编号", self._rotate_ops("k-rot-a", until, include_id=False)),
            ("非法编号", self._rotate_ops("k-ghost-209", until)),
        ):
            response = await self._plan(ops)
            self._assert_out_of_scope_403(response, "平台超管 " + label, forbidden_echo=("k-missing", "k-ghost-209"))
            responses.append(response.json())
        self.assertEqual(len({json.dumps(item, sort_keys=True, ensure_ascii=False) for item in responses}), 1,
                         "平台超管不存在/非法目标同响应同文案")
        chat_missing = await self._plan(
            self._rotate_ops("k-missing", until), form=self._rotate_form("k-missing")
        )
        self.assertEqual(chat_missing.json(), responses[0], "平台超管对话线与页面线同响应")
        self._assert_out_of_scope_403(chat_missing, "平台超管对话线不存在")

        # 平台超管无绑定范围：另一组织活跃密钥仍在全量范围内可出计划（不构造“范围外”样本）。
        in_scope = await self._plan(self._rotate_ops("k-org-b-only", until))
        self.assertEqual(in_scope.status_code, 200, in_scope.text)
        self.assertTrue(in_scope.json().get("change_token"))
        main._plans.clear()
        self.assertEqual(len(self.run_admin_calls), run_before + 1, "仅范围内计划进入网关预览")
        self._assert_zero_change(before, audit_before, "平台超管不存在目标拒绝")

    async def test_ac2_apply_precheck_before_reauth_consume_zero_change(self) -> None:
        old = self._row("k-rot-a")
        old_expiry = old["expires_at"]
        until = _utc(timedelta(hours=72))
        ops = self._rotate_ops("k-rot-a", until, create_overrides={"id": "k-209-new-order"})
        plan = await self._plan(ops, reason="应用顺序")
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        run_after_plan = len(self.run_admin_calls)
        audit_before = self._audit_rows()

        # 计划后旧密钥被吊销：应用阶段前置先拒，且不消耗有效二次验证凭证、不烧掉计划令牌。
        self._set_key_fields("k-rot-a", enabled=0)
        snapshot_after_mutation = self._snapshot()
        rejected = await self._apply(token, proof)
        self._assert_status_reject(rejected, REASON_REVOKED, "应用阶段前置拒绝")
        self.assertNotIn("secret", rejected.json())
        self._assert_zero_change(snapshot_after_mutation, audit_before, "应用阶段前置拒绝")
        self.assertEqual(self._row("k-209-new-order"), None, "不得产生孤立新密钥")
        self.assertEqual(self._row("k-rot-a")["expires_at"], old_expiry, "旧密钥到期不得被改")
        self.assertEqual(len(self.run_admin_calls), run_after_plan, "前置拒绝不得调用网关应用")
        self.assertIn(token, main._plans, "前置拒绝不消耗计划令牌")
        self.assertFalse(main._plans[token]["used"], "计划令牌未被标记已用")

        # 恢复旧密钥状态后，同一凭证与同一令牌仍可成功应用 → 证明凭证未被核销。
        self._set_key_fields("k-rot-a", enabled=1)
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1)
        self.assertEqual(self._row("k-rot-a")["expires_at"], until)
        self.assertIsNotNone(self._row("k-209-new-order"))
        self.assertEqual(self.reload_calls, [])

    async def test_ac2_precheck_ordering_before_form_validation_gate_scope_and_multi_target(self) -> None:
        before = self._snapshot()
        audit_before = self._audit_rows()
        run_before = len(self.run_admin_calls)
        until = _utc(timedelta(hours=72))
        self._as(self.root_id, "root", "internal")

        # (a) 计划阶段前置先于网关到期能力门禁：已吊销密钥 + 网关未认到期能力 → 仍报状态原因。
        self.gateway_sees_expiry = False
        try:
            gated = await self._plan(self._rotate_ops("k-revoked", until))
            self._assert_status_reject(gated, REASON_REVOKED, "前置先于到期能力门禁")
            self.assertNotEqual(gated.json().get("error"), "expiry_column_not_seen_by_gateway")
        finally:
            self.gateway_sees_expiry = True

        # (b) 前置先于表单字段校验：表单宽限期非法时先报旧密钥状态原因，而不是 form_validation_failed。
        form_invalid = await self._plan(
            self._rotate_ops("k-revoked", until),
            form=self._rotate_form("k-revoked", grace_hours="0"),
        )
        self._assert_status_reject(form_invalid, REASON_REVOKED, "前置先于表单校验")
        self.assertNotEqual(form_invalid.json().get("error"), "form_validation_failed")

        # (c) 前置先于网关计划：直接提交非 active 轮换组合不调用网关、不签 token、不写审计。
        direct = await self._plan(self._rotate_ops("k-revoked", until))
        self._assert_status_reject(direct, REASON_REVOKED, "直接提交非 active")
        self.assertIsNone(direct.json().get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.run_admin_calls), run_before, "前置拒绝不得调用网关计划")
        self._assert_zero_change(before, audit_before, "前置拒绝")

        # (d) 组合内多条 key.set_expiry 逐条判定，任一不过整单拒绝；操作顺序不影响判定。
        multi = [
            {"op": "key.create", "id": "k-209-new-multi", "user_id": "u-ok", "team_id": "tm-a",
             "organization_id": "org-a", "project_id": "p-a", "note": "多条到期"},
            {"op": "key.set_expiry", "id": "k-rot-a", "expires_at": until},
            {"op": "key.set_expiry", "id": "k-revoked", "expires_at": until},
        ]
        multi_resp = await self._plan(multi)
        self._assert_status_reject(multi_resp, REASON_REVOKED, "组合多目标任一不过")
        reversed_resp = await self._plan(
            self._rotate_ops("k-revoked", until, order="set_expiry_first")
        )
        self._assert_status_reject(reversed_resp, REASON_REVOKED, "操作顺序无关")
        self.assertEqual(main._plans, {})
        self._assert_zero_change(before, audit_before, "多目标/逆序拒绝")

        # (e) 前置先于绑定范围守卫：绑定角色越界组合回统一 out_of_scope 文案。
        self._as(self.orgadmin_id, "orgadmin209", "external")
        scope_resp = await self._plan(
            self._rotate_ops(
                "k-org-b-only",
                until,
                create_overrides={"team_id": "tm-other-org", "organization_id": "org-b", "project_id": "p-b"},
            )
        )
        self._assert_out_of_scope_403(scope_resp, "前置先于范围守卫", forbidden_echo=("只能操作", "只能签发"))
        self.assertEqual(main._plans, {})
        self._assert_zero_change(before, audit_before, "越界组合")

    # ── AC-3：状态/上界/多目标/应用拒绝/网关整单/旧库失败关闭 ─────────────────

    async def test_ac3_direct_submit_non_active_states_reason_matches_prefill_and_zero_change(self) -> None:
        rows = self._rows_from_db()
        conn = sqlite3.connect(Path(main.KEYS_DB))
        conn.row_factory = sqlite3.Row
        try:
            maps = main._load_key_status_maps(conn)
        finally:
            conn.close()
        self.assertIsNotNone(maps)
        now_unix = int(datetime.now(timezone.utc).timestamp())
        status_by_key: dict[str, str] = {
            row["id"]: key_status_mod._new_model_key_status(row, maps, now_unix) for row in rows
        }
        # 用 key_status 动态全集核对夹具覆盖，不写死状态数量；缺任何一个状态即 FAIL。
        covered = set(status_by_key.values())
        missing_statuses = [status for status in key_status_mod.KEY_STATUSES if status not in covered]
        self.assertEqual(missing_statuses, [], "夹具需覆盖 key_status.KEY_STATUSES 全部状态")
        self.assertIn("active", covered)
        non_active = {key_id: status for key_id, status in status_by_key.items() if status != "active"}
        self.assertTrue(non_active, "应存在非 active 夹具")

        before = self._snapshot()
        audit_before = self._audit_rows()
        events_before = len(self._write_confirm_events())
        until = _utc(timedelta(hours=72))
        self._as(self.root_id, "root", "internal")
        for key_id, status in sorted(non_active.items()):
            with self.subTest(key_id=key_id, status=status):
                row = self._row(key_id)
                if status == "revoked":
                    expected_detail = REASON_REVOKED
                elif status == "blocked":
                    expected_detail = REASON_BLOCKED
                elif status == "expired":
                    expected_detail = _reason_expired(str(row["expires_at"]))
                else:
                    expected_detail = _reason_status(status)
                # 对话预填与前置拒绝文案逐字一致。
                proposed = chat_write.propose("key_rotate", {"id": key_id})
                self.assertFalse(proposed.get("ok"), proposed)
                self.assertNotIn("form", proposed, "非 active 不出可提交表单")
                self.assertEqual(proposed.get("error"), expected_detail, "对话预填拒绝文案逐字对齐")

                direct = await self._plan(self._rotate_ops(key_id, until))
                self._assert_status_reject(direct, expected_detail, "直接提交 " + key_id)
                self.assertIsNone(direct.json().get("change_token"))
                self.assertEqual(main._plans, {})
                chat_line = await self._plan(
                    self._rotate_ops(key_id, until), form=self._rotate_form(key_id)
                )
                self._assert_status_reject(chat_line, expected_detail, "对话线 " + key_id)
                self.assertEqual(self.run_admin_calls, [], "状态前置拒绝不得调用网关")
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self._write_confirm_events()), events_before)
        self._assert_zero_change(before, audit_before, "非 active 状态拒绝")

    async def test_ac3_upper_bounds_original_and_8760_equality_allowed_and_rejected_zero_change(self) -> None:
        before = self._snapshot()
        audit_before = self._audit_rows()
        run_before = len(self.run_admin_calls)
        self._as(self.root_id, "root", "internal")

        old = self._row("k-rot-a")
        old_expiry = old["expires_at"]
        later_than_old = _shift_utc(old_expiry, timedelta(hours=1))
        over_old = await self._plan(self._rotate_ops("k-rot-a", later_than_old))
        self._assert_status_reject(over_old, UPPER_ORIGINAL_DETAIL, "晚于原到期")
        chat_over_old = await self._plan(
            self._rotate_ops("k-rot-a", later_than_old),
            form=self._rotate_form("k-rot-a"),
        )
        self._assert_status_reject(chat_over_old, UPPER_ORIGINAL_DETAIL, "对话线晚于原到期")
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.run_admin_calls), run_before, "上界拒绝不得调用网关")

        # 等于原到期允许（计划成功、零变化）。
        equal_old = await self._plan(self._rotate_ops("k-rot-a", old_expiry))
        self.assertEqual(equal_old.status_code, 200, equal_old.text)
        self.assertTrue(equal_old.json().get("change_token"), "等于原到期应允许")
        main._plans.clear()
        run_after_equal = len(self.run_admin_calls)
        self.assertEqual(run_after_equal, run_before + 1)

        # 晚于当前时刻 + 8760 小时：永不过期旧密钥与长到期旧密钥同文案拒绝。
        over_cap = _utc(timedelta(hours=8761))
        for key_id in ("k-rot-null", "k-rot-long"):
            with self.subTest(key_id=key_id):
                response = await self._plan(self._rotate_ops(key_id, over_cap))
                self._assert_status_reject(response, UPPER_8760_DETAIL, "超过 8760 小时上限")
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.run_admin_calls), run_after_equal, "上界拒绝不得调用网关")
        # 等于当前时刻 + 8760 小时允许（相对当前时间现场构造，服务端当前时刻不早于构造时刻）。
        equal_cap = await self._plan(self._rotate_ops("k-rot-null", _utc(timedelta(hours=8760))))
        self.assertEqual(equal_cap.status_code, 200, equal_cap.text)
        self.assertTrue(equal_cap.json().get("change_token"), "等于 8760 小时上限应允许")
        main._plans.clear()
        run_after_equal_cap = len(self.run_admin_calls)
        self.assertEqual(run_after_equal_cap, run_after_equal + 1)

        # 时间不可解析或已过去：交既有表单校验拒绝（form_validation_failed），不是状态/上界拒绝。
        for value in ("not-a-time", _utc(-timedelta(hours=1))):
            with self.subTest(bad_time=value):
                response = await self._plan(self._rotate_ops("k-rot-a", value))
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "form_validation_failed", body)
                self.assertTrue(
                    any(item.get("field") == "expires_at" for item in body.get("errors", [])), body
                )
                self.assertIsNone(body.get("change_token"))
                self.assertEqual(main._plans, {})
        self.assertEqual(len(self.run_admin_calls), run_after_equal_cap, "非法时间不得进入网关")
        self._assert_zero_change(before, audit_before, "上界与非法时间拒绝")

    async def test_ac3_apply_stage_rejects_non_active_old_key_zero_change(self) -> None:
        self._as(self.root_id, "root", "internal")
        until = _utc(timedelta(hours=72))

        # 封禁后应用：422 逐字原因、零变化、不调用网关应用、不核销凭证。
        plan = await self._plan(
            self._rotate_ops("k-rot-a", until, create_overrides={"id": "k-209-new-blocked"}),
            reason="应用阶段封禁",
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        run_after_plan = len(self.run_admin_calls)
        audit_before = self._audit_rows()
        self._set_key_fields("k-rot-a", blocked=1)
        snapshot_blocked = self._snapshot()
        applied = await self._apply(token, proof)
        self._assert_status_reject(applied, REASON_BLOCKED, "应用阶段封禁")
        self.assertNotIn("secret", applied.json())
        self._assert_zero_change(snapshot_blocked, audit_before, "应用阶段封禁拒绝")
        self.assertIsNone(self._row("k-209-new-blocked"))
        self.assertEqual(len(self.run_admin_calls), run_after_plan)

        # 过期后应用：422 原因带库内到期时间。
        plan2 = await self._plan(
            self._rotate_ops("k-rot-null", until, create_overrides={"id": "k-209-new-expired"}),
            reason="应用阶段过期",
        )
        self.assertEqual(plan2.status_code, 200, plan2.text)
        token2 = plan2.json()["change_token"]
        issued2 = await self._reauth(token2)
        self.assertEqual(issued2.status_code, 200, issued2.text)
        proof2 = issued2.json()["reauth_token"]
        run_after_plan2 = len(self.run_admin_calls)
        past_value = _utc(-timedelta(minutes=1))
        self._set_key_fields("k-rot-null", expires_at=past_value)
        snapshot_expired = self._snapshot()
        audit_before2 = self._audit_rows()
        applied2 = await self._apply(token2, proof2)
        self._assert_status_reject(applied2, _reason_expired(past_value), "应用阶段过期")
        self._assert_zero_change(snapshot_expired, audit_before2, "应用阶段过期拒绝")
        self.assertIsNone(self._row("k-209-new-expired"))
        self.assertEqual(len(self.run_admin_calls), run_after_plan2)

    async def test_legacy_identity_db_missing_and_unreadable_platform_admin_503_zero_change(self) -> None:
        original_snapshot = self._snapshot()
        audit_before = self._audit_rows()
        run_before = len(self.run_admin_calls)
        until = _utc(timedelta(hours=72))
        self._as(self.root_id, "root", "internal")
        for label, db_path in (
            ("未接身份库", ""),
            ("文件不存在", str(self.keys_missing)),
            ("读不了", str(self.keys_dir)),
        ):
            with self.subTest(case=label):
                with mock.patch.object(main, "KEYS_DB", db_path):
                    response = await self._plan(self._rotate_ops("k-rot-a", until))
                    self.assertEqual(response.status_code, 503, (label, response.text))
                    body = response.json()
                    self.assertEqual(body.get("error"), "identity_model_not_ready")
                    detail = str(body.get("detail") or "")
                    self.assertIn("身份库", detail)
                    self.assertIn("admin migrate", detail)
                    self.assertIsNone(body.get("change_token"))
                    self.assertEqual(main._plans, {})
                    # 无绑定账号的绑定无法推导 → 矩阵先拒（403 forbidden / no_binding），零变化。
                    self._as(self.nobind_id, "nobind209", "external")
                    denied = await self._plan(self._rotate_ops("k-rot-a", until))
                    self.assertEqual(denied.status_code, 403, (label, denied.text))
                    denied_body = denied.json()
                    self.assertEqual(denied_body.get("error"), "forbidden")
                    self.assertEqual(denied_body.get("action"), "key.write")
                    self.assertEqual(denied_body.get("reason"), "no_binding")
                    self.assertIsNone(denied_body.get("change_token"))
                    self._as(self.root_id, "root", "internal")
        self.assertEqual(len(self.run_admin_calls), run_before, "身份库未就绪不得调用网关")
        self.assertEqual(main._plans, {})
        self._assert_zero_change(original_snapshot, audit_before, "身份库未就绪")

    async def test_contract_shared_key_rotation_helper_and_prefill_parity(self) -> None:
        admin_root = Path(__file__).resolve().parents[2]
        helper_path = admin_root / "server" / "core" / "key_rotation.py"
        self.assertTrue(helper_path.is_file(), "设计确认的只读轮换助手应在 server/core/key_rotation.py")
        importlib.import_module("server.core.key_rotation")
        for relative in ("server/system/change_flow.py", "server/chat/prefills/config_prefills.py"):
            source = (admin_root / relative).read_text(encoding="utf-8")
            self.assertIn(
                "key_rotation",
                source,
                f"{relative} 应通过 server.core.key_rotation 共用旧密钥快照/状态判定/拒绝文案与前置",
            )


def chat_validate(kind: str, values: dict) -> list[dict]:
    from server.chat.validation import validate_detailed

    return validate_detailed(kind, values, chat_write.WRITE_KINDS)


if __name__ == "__main__":
    unittest.main()
