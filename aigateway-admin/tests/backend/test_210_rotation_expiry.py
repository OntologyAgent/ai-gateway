"""议题 #210：轮换继承归属与默认归属、独立修改/清空到期、文案与预填、老库/权限/重放边界。

测试方案：docs/test/210-轮换继承与到期独立编辑.md。本文件只放测试与测试夹具，不改实现。
- AC-1：页面与对话轮换继承全归属组合（团队成员/团队服务账号带项目，个人/Agent 不带项目）与默认
  应用/工具；备注默认「轮换自 旧编号」可改；旧密钥归属与默认归属不变；明文一次、审计无明文；
  旧归属失效时预览与应用拒绝、整单零变化、旧到期不改。
- AC-2：页面/对话独立改期与清空（null=永不过期）只产出单条 key.set_expiry、差异仅含到期、不重载；
  已过期恢复、已吊销/已封禁仍失败；不存在/过去/非法时间、取消、缺/错/过期/已用二次验证、
  无权限与跨范围零变化。
- AC-3：已过期密钥对话预填回显库内原到期；草稿校验跳过「晚于当前时刻」保留格式与完整提交/网关
  校验；对话到期表单文案写明明确选择与恢复可用。
- AC-4：缺到期列、网关未认/结构报告取不到、未完成新身份模型迁移三类老库失败关闭零变化；
  无权限/跨范围拒绝；轮换重放不重签、无明文、不再次改到期、不增审计；独立改期/清空不改归属。

时间全部相对当前 UTC 生成，不写死绝对日期；明文与哈希哨兵都是明显假值。
管理面后端用临时 SQLite 与按网关语义的假实现（预览只回差异不写库、应用校验失败整单不写、
key.create 继承归属与默认归属、key.set_expiry 只写到期）模拟 `_run_admin`；数据面真实落库与
校验由既有 `gateway` 测试守卫与人工验收覆盖。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import write as chat_write
from server.chat.validation import validate_detailed

PASSWORD = "StrongPassw0rd!210"
WRONG_PASSWORD = "StrongPassw0rd!210-wrong"
# 明显测试哨兵：不是真实密钥格式，只用于「出现次数 / 零泄露」断言。
PLAINTEXT_SENTINEL = "agw-test-sentinel-210-" + "s" * 40
HASH_SENTINEL_PREFIX = "H210-SENTINEL-"

FUTURE_Z = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
LATER_Z = (datetime.now(timezone.utc) + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
SOON_Z = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
PAST_Z = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
FUTURE_PLUS8 = (datetime.now(timezone.utc) + timedelta(days=30)).astimezone(
    timezone(timedelta(hours=8))
).strftime("%Y-%m-%dT%H:%M:%S+08:00")
GRACE_Z = (datetime.now(timezone.utc) + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")

NEW_MODEL_TABLES = {
    "users": ("id", "tenant_id", "enabled", "status"),
    "teams": ("id", "tenant_id", "organization_id", "enabled"),
    "organization_memberships": ("user_id", "organization_id", "enabled"),
    "team_memberships": ("team_id", "user_id", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "enabled"),
    "agents": ("id", "tenant_id", "enabled", "kill_switch"),
    "organizations": ("id", "tenant_id", "enabled"),
}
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


def _utc(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def _instant(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def _normalize_utc_z(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identity_db(path: Path, *, with_expiry_column: bool = True) -> None:
    expires_col = "expires_at TEXT," if with_expiry_column else ""
    conn = sqlite3.connect(path)
    conn.executescript(
        f"""
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT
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
            team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
            PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE dictionary_entries (
            kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
            PRIMARY KEY (kind, id)
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT,
            {expires_col}
            key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
            blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
        );
        """
    )
    conn.executescript(
        """
        INSERT INTO organizations VALUES ('o-on','t1','internal',1,'研发部');
        INSERT INTO organizations VALUES ('o-other','t1','internal',1,'外部');
        INSERT INTO users VALUES ('u-on','t1','internal','alice','Alice','Alice',1,'active');
        INSERT INTO users VALUES ('u-off','t1','internal','bob','Bob','Bob',0,'disabled');
        INSERT INTO users VALUES ('u-other','t1','internal','carol','Carol','Carol',1,'active');
        INSERT INTO organization_memberships VALUES ('u-on','o-on','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-off','o-on','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-other','o-other','org_member',1);
        INSERT INTO teams VALUES ('tm-on','t1','o-on','团队一','team-one','研发团队',1);
        INSERT INTO teams VALUES ('tm-other','t1','o-other','团队二','team-two','外部团队',1);
        INSERT INTO team_memberships VALUES ('tm-on','u-on','admin',1);
        INSERT INTO team_memberships VALUES ('tm-on','u-off','member',1);
        INSERT INTO team_memberships VALUES ('tm-other','u-other','admin',1);
        INSERT INTO projects VALUES ('p-on','t1','tm-on','proj-one','项目一','研发项目',1);
        INSERT INTO projects VALUES ('p-other','t1','tm-other','proj-two','项目二','外部项目',1);
        INSERT INTO agents VALUES ('a-on','t1','Agent 1',1,0);
        INSERT INTO dictionary_entries VALUES ('application','app-1','t1','应用一',1);
        INSERT INTO dictionary_entries VALUES ('application','app-off','t1','停用应用',0);
        INSERT INTO dictionary_entries VALUES ('tool','tool-1','t1','工具一',1);
        INSERT INTO dictionary_entries VALUES ('tool','tool-off','t1','停用工具',0);
        """
    )
    if not with_expiry_column:
        _insert_key(
            conn,
            "k-legacy",
            user_id="u-on",
            team_id="tm-on",
            organization_id="o-on",
            project_id="p-on",
            default_project_id="p-on",
            default_app="app-1",
            default_tool="tool-1",
            expires=None,
        )
        conn.commit()
        conn.close()
        return
    rows = [
        # id, user, team, org, project, default_project, app, tool, agent, is_sa, expires, enabled, blocked, note
        ("k-team-proj", "u-on", "tm-on", "o-on", "p-on", "p-on", "app-1", "tool-1", None, 0, FUTURE_Z, 1, 0, "旧备注"),
        ("k-sa-proj", None, "tm-on", "o-on", "p-on", "p-on", "app-1", "tool-1", None, 1, FUTURE_Z, 1, 0, "服务账号"),
        ("k-personal", "u-on", None, "o-on", None, None, None, None, None, 0, FUTURE_Z, 1, 0, "个人"),
        ("k-agent", None, None, "o-on", None, None, "app-1", "tool-1", "a-on", 0, None, 1, 0, "Agent"),
        ("k-active", "u-on", "tm-on", "o-on", "p-on", "p-on", "app-1", "tool-1", None, 0, FUTURE_Z, 1, 0, "active"),
        ("k-null", "u-on", None, "o-on", None, None, None, None, None, 0, None, 1, 0, "null"),
        ("k-expired", "u-on", None, "o-on", None, None, None, None, None, 0, PAST_Z, 1, 0, "expired"),
        ("k-revoked", "u-on", None, "o-on", None, None, None, None, None, 0, FUTURE_Z, 0, 0, "revoked"),
        ("k-blocked", "u-on", None, "o-on", None, None, None, None, None, 0, FUTURE_Z, 1, 1, "blocked"),
        ("k-other", "u-other", "tm-other", "o-other", "p-other", "p-other", None, None, None, 0, FUTURE_Z, 1, 0, "other"),
        ("k-user-off", "u-off", "tm-on", "o-on", "p-on", "p-on", "app-1", "tool-1", None, 0, FUTURE_Z, 1, 0, "user-off"),
        ("k-team-missing", "u-on", "tm-missing", "o-on", None, None, None, None, None, 0, FUTURE_Z, 1, 0, "team-missing"),
        ("k-project-cross", "u-on", "tm-on", "o-on", "p-other", "p-other", "app-1", "tool-1", None, 0, FUTURE_Z, 1, 0, "cross"),
        ("k-app-off", "u-on", "tm-on", "o-on", "p-on", "p-on", "app-off", "tool-1", None, 0, FUTURE_Z, 1, 0, "app-off"),
        ("k-tool-off", "u-on", "tm-on", "o-on", "p-on", "p-on", "app-1", "tool-off", None, 0, FUTURE_Z, 1, 0, "tool-off"),
    ]
    for row in rows:
        key_id, user_id, team_id, org_id, project, default_project, app, tool, agent, is_sa, expires, enabled, blocked, note = row
        _insert_key(
            conn,
            key_id,
            user_id=user_id,
            team_id=team_id,
            organization_id=org_id,
            project_id=project,
            default_project_id=default_project,
            default_app=app,
            default_tool=tool,
            agent_id=agent,
            is_sa=is_sa,
            expires=expires,
            enabled=enabled,
            blocked=blocked,
            note=note,
        )
    conn.commit()
    conn.close()


def _insert_key(
    conn: sqlite3.Connection,
    key_id: str,
    *,
    user_id: str | None = None,
    team_id: str | None = None,
    organization_id: str | None = None,
    project_id: str | None = None,
    default_project_id: str | None = None,
    default_app: str | None = None,
    default_tool: str | None = None,
    agent_id: str | None = None,
    is_sa: int = 0,
    expires: str | None = None,
    enabled: int = 1,
    blocked: int = 0,
    note: str = "",
) -> None:
    cols = [row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)")]
    values = {
        "id": key_id,
        "tenant_id": "t1",
        "key_hash": HASH_SENTINEL_PREFIX + key_id,
        "enabled": enabled,
        "default_project_id": default_project_id,
        "default_application_id": default_app,
        "default_tool_id": default_tool,
        "expires_at": expires,
        "key_prefix": "agw-" + key_id[:7],
        "created_at": "2026-12-01T00:00:00Z",
        "note": note,
        "allowed_models": None,
        "blocked": blocked,
        "key_alias": "",
        "user_id": user_id,
        "organization_id": organization_id,
        "team_id": team_id,
        "project_id": project_id,
        "agent_id": agent_id,
        "is_service_account": is_sa,
        "metadata": None,
    }
    use = [col for col in values if col in cols]
    placeholders = ",".join("?" for _ in use)
    conn.execute(
        f"INSERT INTO virtual_keys ({','.join(use)}) VALUES ({placeholders})",
        tuple(values[col] for col in use),
    )


def _unmigrated_db(path: Path) -> None:
    """未完成新身份模型迁移的老库：只有旧 virtual_keys，缺新模型表与新归属列。"""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, key_prefix TEXT, expires_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO virtual_keys VALUES ('k-old','t1',?,1,'agw-old',?)",
        (HASH_SENTINEL_PREFIX + "OLD", FUTURE_Z),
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
            upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);
        INSERT INTO endpoints VALUES ('e-alpha','deepseek','m-alpha','openai_chat','m-alpha','https://example.invalid','chat',10,1);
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


def _keys_state(path: Path) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = {}
        for row in conn.execute("SELECT * FROM virtual_keys ORDER BY id"):
            item = dict(row)
            for field in ("enabled", "blocked", "is_service_account"):
                if field in item:
                    item[field] = bool(item[field])
            rows[item["id"]] = item
        return rows
    finally:
        conn.close()


def _validation_errors(conn: sqlite3.Connection, op: dict) -> list[str]:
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


class RotationExpiry210Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.keys_legacy = root / "keys-legacy.db"
        self.keys_unmigrated = root / "keys-unmigrated.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root_acc, inv = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(inv["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        ops_acc, ops_inv = self.store.create_account("ops", "internal", "Ops", created_by=self.root_id)
        self.store.accept_invite(ops_inv["token"], PASSWORD)
        self.ops_id = ops_acc["id"]
        self.perm.set_role(self.ops_id, "ops", updated_by="test")
        ext_acc, ext_inv = self.store.create_account("ext", "external", "Ext", created_by=self.root_id)
        self.store.accept_invite(ext_inv["token"], PASSWORD)
        self.ext_id = ext_acc["id"]
        self.perm.set_role(self.ext_id, "org_admin", updated_by="test")

        _identity_db(self.keys, with_expiry_column=True)
        _identity_db(self.keys_legacy, with_expiry_column=False)
        _unmigrated_db(self.keys_unmigrated)
        for path in (self.keys, self.keys_legacy):
            conn = sqlite3.connect(path)
            conn.execute(
                "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
                "VALUES (?, 'o-on', 'org_admin', 1)",
                (self.ext_id,),
            )
            conn.commit()
            conn.close()
        _registry_db(self.registry)
        _usage_db(self.usage)

        self.ctx = self._ctx(self.root_id, "root")
        self.run_admin_calls: list[dict] = []
        self.reload_calls: list[str] = []
        self.gateway_sees_expiry = True

        async def fake_gateway_reload():
            self.reload_calls.append("reload")
            return {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

        async def fake_gateway_sees_expiry():
            return self.gateway_sees_expiry

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append({"doc": doc, "plan_only": plan_only})
            ops = [op for op in doc.get("ops", []) if isinstance(op, dict)]
            keys_path = Path(main.KEYS_DB)
            conn = sqlite3.connect(keys_path)
            conn.row_factory = sqlite3.Row
            try:
                cols = _columns(conn, "virtual_keys")
                if "expires_at" not in cols:
                    for op in ops:
                        if (op.get("op") == "key.create" and op.get("expires_at")) or op.get("op") == "key.set_expiry":
                            report = {
                                "ok": False,
                                "errors": ["缺少列：virtual_keys.expires_at（无法写入到期时间）"],
                                "reload_required": False,
                            }
                            return (2, report, "exit 2", None)
                if not _new_model_ready(conn):
                    if any(op.get("op") in ("key.create", "key.set_expiry") for op in ops):
                        report = {
                            "ok": False,
                            "errors": [
                                "身份库未完成新身份模型迁移（缺少 users/teams/organizations 等表或列），"
                                "先运行 admin migrate --keys <path> 补齐"
                            ],
                            "reload_required": False,
                        }
                        return (2, report, "exit 2", None)
                # 先整单校验，任一失败整单不写库（事务语义）。
                for op in ops:
                    name = op.get("op")
                    if name == "key.create":
                        errors = _validation_errors(conn, op)
                        if errors:
                            return (2, {"ok": False, "errors": errors, "reload_required": False}, "exit 2", None)
                    elif name == "key.set_expiry":
                        key_id = str(op.get("id") or "")
                        found = conn.execute("SELECT id FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
                        if found is None:
                            return (
                                2,
                                {"ok": False, "errors": ["密钥不存在：" + key_id], "reload_required": False},
                                "exit 2",
                                None,
                            )
                    else:
                        return (2, {"ok": False, "errors": ["未支持的测试操作：" + str(name)]}, "exit 2", None)
                changes: list[dict] = []
                secret = None
                for op in ops:
                    name = op.get("op")
                    if name == "key.create":
                        key_id = str(op.get("id") or ("k-new-" + doc["change_id"]))
                        expires = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                        after = {
                            "id": key_id,
                            "enabled": True,
                            "expires_at": expires,
                            "key_prefix": "agw-new",
                            "note": op.get("note") or "",
                            "user_id": op.get("user_id"),
                            "team_id": op.get("team_id"),
                            "organization_id": op.get("organization_id"),
                            "project_id": op.get("project_id"),
                            "default_project_id": op.get("project_id"),
                            "default_application_id": op.get("application_id"),
                            "default_tool_id": op.get("tool_id"),
                            "agent_id": op.get("agent_id"),
                            "is_service_account": bool(op.get("service_account")),
                        }
                        changes.append({"op": "key.create", "id": key_id, "before": None, "after": after})
                        if not plan_only:
                            key_hash = hashlib.sha256(
                                (PLAINTEXT_SENTINEL + "|" + key_id + "|" + doc["change_id"]).encode()
                            ).hexdigest()
                            _insert_key(
                                conn,
                                key_id,
                                user_id=op.get("user_id"),
                                team_id=op.get("team_id"),
                                organization_id=op.get("organization_id"),
                                project_id=op.get("project_id"),
                                default_project_id=op.get("project_id"),
                                default_app=op.get("application_id"),
                                default_tool=op.get("tool_id"),
                                agent_id=op.get("agent_id"),
                                is_sa=1 if op.get("service_account") else 0,
                                expires=expires,
                                note=op.get("note") or "",
                            )
                            conn.execute(
                                "UPDATE virtual_keys SET key_hash = ? WHERE id = ?", (key_hash, key_id)
                            )
                            secret = PLAINTEXT_SENTINEL
                    elif name == "key.set_expiry":
                        key_id = str(op.get("id") or "")
                        raw = conn.execute("SELECT * FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
                        before = {field: raw[field] for field in PUBLIC_KEY_FIELDS if field in raw.keys()}
                        new_expires = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                        after = {**before, "expires_at": new_expires}
                        changes.append({"op": "key.set_expiry", "id": key_id, "before": before, "after": after})
                        if not plan_only:
                            conn.execute(
                                "UPDATE virtual_keys SET expires_at = ? WHERE id = ?",
                                (new_expires, key_id),
                            )
                if not plan_only:
                    conn.commit()
                return (0, {"ok": True, "changes": changes, "reload_required": False}, "exit 0", secret)
            finally:
                conn.close()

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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.perm.get_role(account_id)),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_gateway_sees_expiry", side_effect=fake_gateway_sees_expiry),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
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

    # ── 助手 ──────────────────────────────────────────────────────────────

    def _ctx(self, account_id: str, login_name: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login_name,
            "display_name": login_name,
            "kind": "internal",
            "session_id": "sess-210",
        }

    def _state(self, path: Path | None = None) -> dict[str, dict]:
        return _keys_state(path or Path(main.KEYS_DB))

    def _set_expiry(self, key_id: str, value: str | None) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE virtual_keys SET expires_at = ? WHERE id = ?", (value, key_id))
        conn.commit()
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
        out = []
        for row in rows:
            detail = json.loads(row["detail"] or "{}")
            out.append({"method": row["method"], **detail})
        return out

    async def _plan(self, ops: list[dict], reason: str = "210 测试"):
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _reauth(self, change_token: str, password: str):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": password}
        )

    async def _apply(self, change_token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": change_token}, headers=headers
        )

    async def _plan_and_apply(self, ops: list[dict], reason: str = "210 测试"):
        plan = await self._plan(ops, reason=reason)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        token = body.get("change_token")
        self.assertTrue(token, body)
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        applied = await self._apply(token, issued.json()["reauth_token"])
        return body, token, issued.json()["reauth_token"], applied

    def _rotation_ops(
        self,
        old: dict,
        *,
        grace_until: str | None = None,
        note: str | None = None,
        project_id: str | None = None,
        application_id: str | None = None,
        tool_id: str | None = None,
        new_expires_at: str = "",
    ) -> list[dict]:
        """按两线同一形状组装轮换 ops：继承旧密钥归属/默认归属（可显式覆盖） + 旧密钥设宽限。"""
        create: dict = {"op": "key.create"}
        for field in ("user_id", "team_id", "organization_id", "agent_id"):
            if old.get(field):
                create[field] = old[field]
        if old.get("is_service_account"):
            create["service_account"] = True
        project = old.get("project_id") or old.get("default_project_id") or ""
        if project_id is not None:
            project = project_id
        if project:
            create["project_id"] = project
        app = old.get("default_application_id") or ""
        if application_id is not None:
            app = application_id
        if app:
            create["application_id"] = app
        tool = old.get("default_tool_id") or ""
        if tool_id is not None:
            tool = tool_id
        if tool:
            create["tool_id"] = tool
        create["note"] = note if note is not None else ("轮换自 " + str(old["id"]))
        if new_expires_at:
            create["expires_at"] = new_expires_at
        until = grace_until or _utc(timedelta(hours=72))
        old_expires = old.get("expires_at")
        if old_expires:
            until = min(_normalize_utc_z(until), _normalize_utc_z(old_expires))
        return [create, {"op": "key.set_expiry", "id": old["id"], "expires_at": until}]

    # ── AC-1：轮换继承全归属组合与默认归属 ────────────────────────────────

    async def test_ac1_rotation_inherits_all_ownership_and_defaults_on_both_lines(self):
        combos = [
            ("k-team-proj", "团队成员（带项目）"),
            ("k-sa-proj", "团队服务账号（带项目）"),
            ("k-personal", "个人（不带项目）"),
            ("k-agent", "Agent（不带项目）"),
        ]
        for key_id, label in combos:
            with self.subTest(combo=label):
                before_state = self._state()
                old = before_state[key_id]
                proposed = chat_write.propose("key_rotate", {"id": key_id})
                self.assertTrue(proposed["ok"], proposed)
                prefill = proposed["prefill"]
                defaults = proposed["defaults"]
                expected_project = old.get("project_id") or old.get("default_project_id") or ""
                self.assertEqual(prefill["user_id"], old.get("user_id") or "")
                self.assertEqual(prefill["team_id"], old.get("team_id") or "")
                self.assertEqual(prefill["organization_id"], old.get("organization_id") or "")
                self.assertEqual(prefill["agent_id"], old.get("agent_id") or "")
                self.assertEqual(prefill["service_account"], "1" if old.get("is_service_account") else "0")
                self.assertEqual(prefill["project_id"], expected_project)
                self.assertEqual(prefill["application_id"], old.get("default_application_id") or "")
                self.assertEqual(prefill["tool_id"], old.get("default_tool_id") or "")
                self.assertEqual(prefill["note"], "轮换自 " + key_id, "新密钥备注默认提示轮换自旧编号")
                self.assertEqual(prefill["grace_hours"], "72")
                self.assertEqual(prefill["old_expires_at"], old.get("expires_at") or "")
                # 对话隐藏默认字段带入继承归属与旧到期
                self.assertEqual(defaults.get("id"), key_id)
                for field in ("user_id", "team_id", "organization_id", "agent_id", "service_account"):
                    if prefill[field]:
                        self.assertEqual(defaults.get(field), prefill[field], field)
                if prefill["old_expires_at"]:
                    self.assertEqual(defaults.get("old_expires_at"), prefill["old_expires_at"])
                self.assertEqual(self._state(), before_state, "预填轮换只读，不改库")

                # 对话轮换可改默认归属与备注
                override = chat_write.propose(
                    "key_rotate",
                    {
                        "id": key_id,
                        "note": "自定义备注-210",
                        "project_id": "",
                        "application_id": "app-1",
                        "tool_id": "tool-1",
                    },
                )
                self.assertTrue(override["ok"], override)
                self.assertEqual(override["prefill"]["note"], "自定义备注-210")
                self.assertEqual(override["prefill"]["project_id"], "")
                self.assertEqual(override["prefill"]["application_id"], "app-1")
                self.assertEqual(override["prefill"]["tool_id"], "tool-1")

                # 页面轮换只继承、对话可改：两线继承结果一致
                page_ops = self._rotation_ops(old, new_expires_at=FUTURE_Z if key_id == "k-team-proj" else "")
                chat_ops = self._rotation_ops(
                    old,
                    project_id=prefill["project_id"],
                    application_id=prefill["application_id"],
                    tool_id=prefill["tool_id"],
                    note=prefill["note"],
                    new_expires_at=FUTURE_Z if key_id == "k-team-proj" else "",
                )
                self.assertEqual(page_ops, chat_ops, "两线轮换产出的 key.create + key.set_expiry 一致")
                self.assertEqual([op["op"] for op in chat_ops], ["key.create", "key.set_expiry"])
                create_op = chat_ops[0]
                self.assertEqual(create_op.get("project_id", ""), expected_project)
                self.assertEqual(create_op.get("application_id", ""), old.get("default_application_id") or "")
                self.assertEqual(create_op.get("tool_id", ""), old.get("default_tool_id") or "")
                if old.get("is_service_account"):
                    self.assertIs(create_op.get("service_account"), True)
                if not expected_project:
                    self.assertNotIn("project_id", create_op, "个人与 Agent 不带项目")
                self.assertEqual(chat_ops[1]["id"], key_id)
                self.assertLessEqual(
                    _instant(chat_ops[1]["expires_at"]),
                    _instant(old["expires_at"]) if old.get("expires_at") else _instant(chat_ops[1]["expires_at"]),
                    "旧到期不延长",
                )

                plan_resp = await self._plan(chat_ops, reason="AC-1 轮换继承 " + label)
                self.assertEqual(plan_resp.status_code, 200, plan_resp.text)
                plan = plan_resp.json()
                self.assertFalse(plan["report"]["reload_required"], "密钥变更不需要重载")
                self.assertEqual(plan["exit_code"], 0, plan)
                self.assertEqual(plan["report"]["changes"][0]["op"], "key.create")
                self.assertEqual(plan["report"]["changes"][1]["op"], "key.set_expiry")
                self.assertEqual(
                    plan["reauth"],
                    {"required": True, "ops": ["key.create", "key.set_expiry"], "ttl_seconds": main.REAUTH_TTL_SECONDS},
                )
                self.assertNotIn(PLAINTEXT_SENTINEL, plan_resp.text, "预览不含明文")
                self.assertEqual(self._state(), before_state, "预览不写库")
                token = plan["change_token"]
                self.assertTrue(token, plan)
                issued = await self._reauth(token, PASSWORD)
                self.assertEqual(issued.status_code, 200, issued.text)
                proof = issued.json()["reauth_token"]
                applied = await self._apply(token, proof)

                self.assertEqual(applied.status_code, 200, applied.text)
                applied_body = applied.json()
                self.assertEqual(applied_body["exit_code"], 0)
                self.assertFalse(applied_body["reload"]["called"], "应用不触发重载")
                self.assertEqual(self.reload_calls, [])
                self.assertEqual(applied_body["secret"], PLAINTEXT_SENTINEL, "明文只在首次成功应用出现")
                self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1, "明文只出现一次")
                new_id = next(
                    item["id"] for item in applied_body["report"]["changes"] if item["op"] == "key.create"
                )
                after_state = self._state()
                self.assertEqual(len(after_state), len(before_state) + 1, "新增一把密钥")
                new_row = after_state[new_id]
                old_after = after_state[key_id]
                for field in (
                    "user_id",
                    "team_id",
                    "organization_id",
                    "agent_id",
                    "is_service_account",
                    "project_id",
                    "default_project_id",
                    "default_application_id",
                    "default_tool_id",
                ):
                    self.assertEqual(new_row.get(field), old.get(field), "新密钥继承 " + field)
                self.assertEqual(new_row["note"], "轮换自 " + key_id)
                if key_id == "k-team-proj":
                    self.assertEqual(new_row["expires_at"], _normalize_utc_z(FUTURE_Z))
                # 旧密钥归属与默认归属不变，只改到期到宽限截止
                old_without_expires = {k: v for k, v in old.items() if k != "expires_at"}
                old_after_without_expires = {k: v for k, v in old_after.items() if k != "expires_at"}
                self.assertEqual(old_after_without_expires, old_without_expires, "旧密钥归属与默认归属不变")
                self.assertEqual(old_after["expires_at"], chat_ops[1]["expires_at"])
                # 审计可查且不含明文
                events = self._write_confirm_events()
                self.assertTrue(any(item.get("execution_ref") == applied_body["change_id"] for item in events))
                serialized_events = json.dumps(events, ensure_ascii=False)
                self.assertNotIn(PLAINTEXT_SENTINEL, serialized_events, "审计不含明文")
                listed = await self.client.get("/api/keys")
                self.assertEqual(listed.status_code, 200, listed.text)
                self.assertNotIn(PLAINTEXT_SENTINEL, listed.text)
                changes = await self.client.get("/api/changes?limit=50")
                self.assertEqual(changes.status_code, 200, changes.text)
                self.assertNotIn(PLAINTEXT_SENTINEL, changes.text)

    async def test_ac1_invalid_old_ownership_rejects_preview_and_apply_with_zero_change(self):
        # #209 同步：旧密钥归属链失效（状态非 active）的直接提交由共用轮换前置在计划/应用阶段拒绝，
        # 422 change_document_rejected 逐字原因与对话预填一致、不调用网关、零变化；默认应用/工具
        # 停用不改变旧密钥状态，仍由网关校验按既有 200 报告拒绝。
        precheck_cases = [
            ("k-user-off", "这把密钥当前状态为「用户已停用」，不能轮换"),
            ("k-team-missing", "这把密钥当前状态为「团队缺失」，不能轮换"),
            ("k-project-cross", "这把密钥当前状态为「项目与团队不一致」，不能轮换"),
        ]
        for key_id, expected_reason in precheck_cases:
            with self.subTest(key_id=key_id):
                before = self._state()
                old = before[key_id]
                proposed = chat_write.propose("key_rotate", {"id": key_id})
                self.assertFalse(proposed.get("ok"), proposed)
                self.assertEqual(proposed.get("error"), expected_reason, "前置拒绝文案与对话预填一字不差")
                ops = self._rotation_ops(old)
                calls_before = len(self.run_admin_calls)
                plan = await self._plan(ops, reason="AC-1 旧归属失效 " + key_id)
                self.assertEqual(plan.status_code, 422, plan.text)
                body = plan.json()
                self.assertEqual(
                    body,
                    {
                        "error": "change_document_rejected",
                        "detail": expected_reason,
                        "exit_code": 2,
                    },
                    "旧密钥归属链失效由共用轮换前置在计划阶段拒绝",
                )
                self.assertIsNone(body.get("change_token"), "被拒计划不得签发确认令牌")
                self.assertEqual(main._plans, {})
                self.assertEqual(self._state(), before, "被拒不得落库（无新密钥、旧到期不改）")
                self.assertEqual(len(self.run_admin_calls), calls_before, "前置拒绝不得调用网关")
                denied = await self._apply("forged-change-token-210")
                self.assertEqual(denied.status_code, 422)
                self.assertEqual(denied.json()["error"], "change_token_invalid")
                self.assertEqual(self._state(), before, "直接提交被拒零变化")
                self.assertNotIn(PLAINTEXT_SENTINEL, plan.text)

        gateway_cases = [
            ("k-app-off", "默认应用 app-off 已停用"),
            ("k-tool-off", "默认工具 tool-off 已停用"),
        ]
        for key_id, expected_reason in gateway_cases:
            with self.subTest(key_id=key_id):
                before = self._state()
                old = before[key_id]
                ops = self._rotation_ops(old)
                plan = await self._plan(ops, reason="AC-1 旧归属失效 " + key_id)
                self.assertEqual(plan.status_code, 200, plan.text)
                body = plan.json()
                self.assertEqual(body["exit_code"], 2, body)
                self.assertIs(body["report"]["ok"], False)
                errors_text = "；".join(str(item) for item in body["report"].get("errors", []))
                self.assertIn(expected_reason, errors_text, "拒绝原因可读：" + errors_text)
                self.assertIsNone(body.get("change_token"), "被拒计划不得签发确认令牌")
                self.assertEqual(main._plans, {})
                self.assertEqual(self._state(), before, "被拒不得落库（无新密钥、旧到期不改）")
                self.assertEqual(self.run_admin_calls[-1]["plan_only"], True)
                denied = await self._apply("forged-change-token-210")
                self.assertEqual(denied.status_code, 422)
                self.assertEqual(denied.json()["error"], "change_token_invalid")
                self.assertEqual(self._state(), before, "直接提交被拒零变化")
                self.assertNotIn(PLAINTEXT_SENTINEL, plan.text)

        # 预览通过后旧归属失效：应用阶段前置重查拒绝，整单零变化（旧到期不改、无新密钥）
        with self.subTest(case="apply_recheck"):
            before = self._state()
            old = before["k-team-proj"]
            ops = self._rotation_ops(old)
            plan = await self._plan(ops, reason="AC-1 应用前归属变化")
            self.assertEqual(plan.status_code, 200, plan.text)
            token = plan.json()["change_token"]
            self.assertTrue(token, plan.text)
            issued = await self._reauth(token, PASSWORD)
            self.assertEqual(issued.status_code, 200, issued.text)
            conn = sqlite3.connect(self.keys)
            conn.execute("UPDATE users SET enabled = 0, status = 'disabled' WHERE id = 'u-on'")
            conn.commit()
            conn.close()
            state_before_apply = self._state()
            calls_before_apply = len(self.run_admin_calls)
            applied = await self._apply(token, issued.json()["reauth_token"])
            self.assertEqual(applied.status_code, 422, applied.text)
            applied_body = applied.json()
            self.assertEqual(
                applied_body,
                {
                    "error": "change_document_rejected",
                    "detail": "这把密钥当前状态为「用户已停用」，不能轮换",
                    "exit_code": 2,
                },
                "应用阶段前置重查旧密钥状态拒绝，整单不生效",
            )
            self.assertNotIn("secret", applied_body)
            self.assertNotIn(PLAINTEXT_SENTINEL, applied.text)
            self.assertEqual(len(self.run_admin_calls), calls_before_apply, "前置拒绝不得调用网关应用")
            self.assertEqual(self._state(), state_before_apply, "应用拒绝整单零变化")
            self.assertEqual(self._state()["k-team-proj"]["expires_at"], old["expires_at"], "旧到期不被改")

    # ── AC-2：独立修改 / 清空到期 ────────────────────────────────────────

    async def test_ac2_edit_expiry_and_clear_change_only_expiry_without_reload(self):
        before_state = self._state()
        # 页面/对话均产出单条 key.set_expiry：改到将来
        before = self._state()["k-active"]
        _, _, _, applied = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-active", "expires_at": LATER_Z}],
            reason="AC-2 改到将来",
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertFalse(applied_body["reload"]["called"])
        self.assertEqual(self.reload_calls, [])
        self.assertNotIn("secret", applied_body, "改到期不返回明文")
        self.assertNotIn(PLAINTEXT_SENTINEL, applied.text)
        changes = applied_body["report"]["changes"]
        self.assertEqual(len(changes), 1, "只有到期变化产出单条 key.set_expiry")
        self.assertEqual(changes[0]["op"], "key.set_expiry")
        diff_keys = {
            key
            for key in set(changes[0]["before"]) | set(changes[0]["after"])
            if changes[0]["before"].get(key) != changes[0]["after"].get(key)
        }
        self.assertEqual(diff_keys, {"expires_at"}, "预览差异只含到期字段")
        after = self._state()["k-active"]
        self.assertEqual(after["expires_at"], _normalize_utc_z(LATER_Z))
        self.assertEqual(
            {k: v for k, v in after.items() if k != "expires_at"},
            {k: v for k, v in before.items() if k != "expires_at"},
            "只改到期，归属与默认归属不变",
        )
        self.assertEqual(self._state()["k-revoked"], before_state["k-revoked"])
        events = self._write_confirm_events()
        self.assertTrue(any(item.get("execution_ref") == applied_body["change_id"] for item in events))
        self.assertNotIn(PLAINTEXT_SENTINEL, json.dumps(events, ensure_ascii=False))

        # 清空为永不过期：expires_at=null，预览 after 为空
        plan = await self._plan([{"op": "key.set_expiry", "id": "k-active", "expires_at": None}])
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["reauth"]["required"])
        self.assertEqual(plan_body["reauth"]["ops"], ["key.set_expiry"])
        self.assertIsNone(plan_body["report"]["changes"][0]["after"]["expires_at"], "清空预览到期为空")
        applied_clear = await self._apply(
            plan_body["change_token"],
            (await self._reauth(plan_body["change_token"], PASSWORD)).json()["reauth_token"],
        )
        self.assertEqual(applied_clear.status_code, 200, applied_clear.text)
        self.assertFalse(applied_clear.json()["reload"]["called"])
        self.assertNotIn("secret", applied_clear.json())
        self.assertIsNone(self._state()["k-active"]["expires_at"], "清空后永不过期")
        self.assertEqual(
            {k: v for k, v in self._state()["k-active"].items() if k != "expires_at"},
            {k: v for k, v in before.items() if k != "expires_at"},
        )

        # 永不过期改为将来：从 null 设到将来
        _, _, _, applied_null = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-null", "expires_at": LATER_Z}], reason="AC-2 null 改将来"
        )
        self.assertEqual(applied_null.status_code, 200, applied_null.text)
        self.assertEqual(self._state()["k-null"]["expires_at"], _normalize_utc_z(LATER_Z))

        # 已过期改到将来、再清空：恢复启用中
        listed_before = {row["id"]: row for row in (await self.client.get("/api/keys")).json()["keys"]}
        self.assertEqual(listed_before["k-expired"]["status"], "expired")
        _, _, _, recovered = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-expired", "expires_at": LATER_Z}], reason="AC-2 过期改将来"
        )
        self.assertEqual(recovered.status_code, 200, recovered.text)
        listed_after = {row["id"]: row for row in (await self.client.get("/api/keys")).json()["keys"]}
        self.assertEqual(listed_after["k-expired"]["status"], "active", "已过期改到将来立即恢复")
        self._set_expiry("k-expired", PAST_Z)
        _, _, _, cleared_expired = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-expired", "expires_at": None}], reason="AC-2 过期清空"
        )
        self.assertEqual(cleared_expired.status_code, 200, cleared_expired.text)
        listed_clear = {row["id"]: row for row in (await self.client.get("/api/keys")).json()["keys"]}
        self.assertEqual(listed_clear["k-expired"]["status"], "active", "已过期清空为永不过期也恢复")
        self.assertIsNone(self._state()["k-expired"]["expires_at"])

        # 已吊销、已封禁：改期或清空后仍不可用
        for key_id, expected_status in (("k-revoked", "revoked"), ("k-blocked", "blocked")):
            for expires in (LATER_Z, None):
                with self.subTest(key_id=key_id, expires=expires):
                    applied_case = await self._plan_and_apply(
                        [{"op": "key.set_expiry", "id": key_id, "expires_at": expires}],
                        reason="AC-2 状态优先级",
                    )
                    self.assertEqual(applied_case[3].status_code, 200, applied_case[3].text)
                    rows = {row["id"]: row for row in (await self.client.get("/api/keys")).json()["keys"]}
                    self.assertEqual(rows[key_id]["status"], expected_status)
                    self.assertNotIn(PLAINTEXT_SENTINEL, applied_case[3].text)

    async def test_ac2_expiry_rejections_cancel_permission_and_reauth_leave_zero_change(self):
        before = self._state()
        # 不存在密钥：预览被拒，不落库
        plan_missing = await self._plan([{"op": "key.set_expiry", "id": "k-missing", "expires_at": LATER_Z}])
        self.assertEqual(plan_missing.status_code, 200, plan_missing.text)
        missing_body = plan_missing.json()
        self.assertEqual(missing_body["exit_code"], 2)
        self.assertIs(missing_body["report"]["ok"], False)
        self.assertIn("密钥不存在", "；".join(missing_body["report"].get("errors", [])))
        self.assertIsNone(missing_body.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self._state(), before)

        # 过去 / 格式非法 / 无时区 / 小数秒 / 不可解析时间：计划入口完整校验 422 且零变化
        calls_after_missing = len(self.run_admin_calls)
        now = datetime.now(timezone.utc)
        bad_values = [
            PAST_Z,
            (now - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S"),
            "not-a-time",
            (now + timedelta(days=30)).strftime("%Y-%m-%d"),
            (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S") + ".123Z",
        ]
        for value in bad_values:
            with self.subTest(value=value):
                plan = await self._plan([{"op": "key.set_expiry", "id": "k-active", "expires_at": value}])
                self.assertEqual(plan.status_code, 422, plan.text)
                body = plan.json()
                self.assertEqual(body.get("error"), "form_validation_failed", body)
                self.assertTrue(any(item.get("field") == "expires_at" for item in body.get("errors", [])))
                self.assertIsNone(body.get("change_token"))
                self.assertEqual(main._plans, {})
                self.assertEqual(self._state(), before)
                self.assertTrue(
                    chat_write.validate_values("key_set_expiry", {"id": "k-active", "expires_at": value}),
                    "对话完整校验同口径拒绝",
                )
        self.assertEqual(len(self.run_admin_calls), calls_after_missing, "非法到期不得进入网关计划")
        self.assertEqual(self._state(), before)

        # 取消（只预览不应用）零变化
        plan = await self._plan([{"op": "key.set_expiry", "id": "k-active", "expires_at": LATER_Z}])
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        self.assertEqual(self._state(), before, "取消/只预览零变化")

        # 缺二次验证：403 零变化、无明文
        missing_proof = await self._apply(token)
        self.assertEqual(missing_proof.status_code, 403, missing_proof.text)
        self.assertEqual(missing_proof.json()["error"], "reauth_required")
        self.assertEqual(self._state(), before)

        # 错二次验证：401 零变化
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertEqual(self._state(), before)

        # 过期二次验证：403 reauth_expired 零变化
        issued_expired = await self._reauth(token, PASSWORD)
        proof_expired = issued_expired.json()["reauth_token"]
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "UPDATE admin_reauth_tokens SET expires_at = 0 WHERE token_hash = ?",
            (hashlib.sha256(proof_expired.encode()).hexdigest(),),
        )
        conn.commit()
        conn.close()
        expired_apply = await self._apply(token, proof_expired)
        self.assertEqual(expired_apply.status_code, 403, expired_apply.text)
        self.assertEqual(expired_apply.json()["error"], "reauth_expired")
        self.assertEqual(self._state(), before)
        self.assertNotIn(PLAINTEXT_SENTINEL, expired_apply.text)

        # 已用二次验证：403 reauth_consumed 零变化
        proof_consumed = self.store.issue_reauth_token(
            self.root_id, "sess-210", main.REAUTH_SCOPE, main._change_context(token), 300
        )["token"]
        ok, _ = self.store.consume_reauth_token(
            proof_consumed, self.root_id, "sess-210", main.REAUTH_SCOPE, main._change_context(token)
        )
        self.assertTrue(ok)
        consumed_apply = await self._apply(token, proof_consumed)
        self.assertEqual(consumed_apply.status_code, 403, consumed_apply.text)
        self.assertEqual(consumed_apply.json()["error"], "reauth_consumed")
        self.assertEqual(self._state(), before)

        # 正确二次验证应用一次后重放：422 change_token_used 零变化、无明文
        issued_fresh = await self._reauth(token, PASSWORD)
        self.assertEqual(issued_fresh.status_code, 200, issued_fresh.text)
        proof = issued_fresh.json()["reauth_token"]
        ok_apply = await self._apply(token, proof)
        self.assertEqual(ok_apply.status_code, 200, ok_apply.text)
        after_apply = self._state()
        self.assertNotIn("secret", ok_apply.json())
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(replay.json()["error"], "change_token_used")
        self.assertEqual(self._state(), after_apply)
        self.assertNotIn(PLAINTEXT_SENTINEL, replay.text)

        # 无 key.write 权限（运维）：计划 403 零变化
        state_now = self._state()
        self.ctx = self._ctx(self.ops_id, "ops")
        for ops in (
            [{"op": "key.set_expiry", "id": "k-active", "expires_at": LATER_Z}],
            self._rotation_ops(state_now["k-team-proj"]),
        ):
            with self.subTest(role="ops", op=ops[0]["op"]):
                denied = await self._plan(ops)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["error"], "forbidden")
                self.assertIsNone(denied.json().get("change_token"))
        self.assertEqual(self._state(), state_now)

        # 绑定范围组织管理员跨范围：改期/清空/轮换 k-other 均 403 零变化
        self.ctx = self._ctx(self.ext_id, "ext")
        for ops in (
            [{"op": "key.set_expiry", "id": "k-other", "expires_at": LATER_Z}],
            [{"op": "key.set_expiry", "id": "k-other", "expires_at": None}],
            self._rotation_ops(state_now["k-other"]),
        ):
            with self.subTest(role="org_admin", op=ops[0]["op"]):
                denied = await self._plan(ops)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["error"], "forbidden")
        self.assertEqual(self._state(), state_now)

        # 跨账号直接应用：平台管理员出计划，运维直接调用 apply 被拒且零变化
        self.ctx = self._ctx(self.root_id, "root")
        root_plan = await self._plan([{"op": "key.set_expiry", "id": "k-active", "expires_at": None}])
        self.assertEqual(root_plan.status_code, 200, root_plan.text)
        root_token = root_plan.json()["change_token"]
        self.ctx = self._ctx(self.ops_id, "ops")
        denied_apply = await self._apply(root_token)
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(denied_apply.json()["error"], "forbidden")
        self.assertEqual(self._state(), state_now)
        self.assertNotIn(PLAINTEXT_SENTINEL, denied_apply.text)

    # ── AC-3：已过期预填与草稿校验、对话表单文案 ─────────────────────────

    async def test_ac3_expired_key_prefill_echoes_stored_expiry_and_draft_validation_rules(self):
        before = self._state()
        # 已过期密钥：预填回显库内原到期而非置空
        proposed = chat_write.propose("key_set_expiry", {"id": "k-expired"})
        self.assertTrue(proposed["ok"], proposed)
        prefill = proposed["prefill"]
        self.assertEqual(prefill["current_expires_at"], PAST_Z)
        self.assertEqual(prefill["expires_at"], PAST_Z, "已过期密钥回显库内原到期，不自动置空")
        expires_field = next(
            field for field in proposed["form"]["fields"] if field["name"] == "expires_at"
        )
        self.assertEqual(expires_field["value"], PAST_Z, "表单字段默认值为库内原到期")
        # 未过期回显当前到期；永不过期留空
        active_prefill = chat_write.propose("key_set_expiry", {"id": "k-active"})
        self.assertTrue(active_prefill["ok"], active_prefill)
        self.assertEqual(active_prefill["prefill"]["expires_at"], FUTURE_Z)
        null_prefill = chat_write.propose("key_set_expiry", {"id": "k-null"})
        self.assertTrue(null_prefill["ok"], null_prefill)
        self.assertEqual(null_prefill["prefill"]["current_expires_at"], "永不过期")
        self.assertEqual(null_prefill["prefill"]["expires_at"], "")

        # 草稿（partial）校验：跳过「晚于当前时刻」以允许回显现状，格式检查保留
        draft_errors = validate_detailed(
            "key_set_expiry",
            {"id": "k-expired", "expires_at": PAST_Z},
            chat_write.WRITE_KINDS,
            partial=True,
        )
        self.assertEqual(draft_errors, [], "草稿校验允许回显已过期原到期：%s" % (draft_errors,))
        draft_bad_format = validate_detailed(
            "key_set_expiry",
            {"id": "k-expired", "expires_at": "not-a-time"},
            chat_write.WRITE_KINDS,
            partial=True,
        )
        self.assertTrue(draft_bad_format, "草稿校验保留格式检查")
        self.assertTrue(any(item.get("field") == "expires_at" for item in draft_bad_format))

        # 完整提交校验与 /api/forms/validate 仍拒绝过去时间且零变化
        full_errors = chat_write.validate_values(
            "key_set_expiry", {"id": "k-expired", "expires_at": PAST_Z}
        )
        self.assertTrue(full_errors, "完整提交仍拒过去时间")
        self.assertIn("晚于当前时刻", "；".join(full_errors))
        form_validate = await self.client.post(
            "/api/forms/validate",
            json={"kind": "key_set_expiry", "values": {"id": "k-expired", "expires_at": PAST_Z}},
        )
        self.assertEqual(form_validate.status_code, 422, form_validate.text)
        body = form_validate.json()
        self.assertEqual(body.get("error"), "form_validation_failed")
        self.assertTrue(any(item.get("field") == "expires_at" for item in body.get("errors", [])))
        self.assertEqual(self._state(), before)

        # 直接提交已过期原到期：计划入口完整校验 422 零变化（不能借草稿规则放行）
        rejected_plan = await self._plan(
            [{"op": "key.set_expiry", "id": "k-expired", "expires_at": PAST_Z}]
        )
        self.assertEqual(rejected_plan.status_code, 422, rejected_plan.text)
        self.assertEqual(rejected_plan.json().get("error"), "form_validation_failed")
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(self._state(), before)

        # 显式工具参数传入过去时间由预填/校验拒绝；合法将来时间接受
        explicit_past = chat_write.propose("key_set_expiry", {"id": "k-expired", "expires_at": PAST_Z})
        self.assertFalse(explicit_past["ok"], explicit_past)
        self.assertTrue(
            any(word in str(explicit_past.get("error") or "") for word in ("晚于当前时刻", "已经过去", "过去")),
            explicit_past,
        )
        explicit_future = chat_write.propose("key_set_expiry", {"id": "k-expired", "expires_at": LATER_Z})
        self.assertTrue(explicit_future["ok"], explicit_future)
        self.assertEqual(explicit_future["prefill"]["expires_at"], LATER_Z)

        # 两条生效路径：改到将来与显式清空（留空）都进入预览并只改到期
        future_ops_outcome = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-expired", "expires_at": LATER_Z}], reason="AC-3 改将来"
        )
        self.assertEqual(future_ops_outcome[3].status_code, 200, future_ops_outcome[3].text)
        rows = {row["id"]: row for row in (await self.client.get("/api/keys")).json()["keys"]}
        self.assertEqual(rows["k-expired"]["status"], "active")
        clear_ops_outcome = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-expired", "expires_at": None}], reason="AC-3 显式清空"
        )
        self.assertEqual(clear_ops_outcome[3].status_code, 200, clear_ops_outcome[3].text)
        self.assertIsNone(self._state()["k-expired"]["expires_at"])
        self.assertEqual(
            {k: v for k, v in self._state()["k-expired"].items() if k != "expires_at"},
            {k: v for k, v in before["k-expired"].items() if k != "expires_at"},
        )

    async def test_ac3_chat_expiry_form_copy_states_explicit_choice_and_recovery(self):
        spec = chat_write.form_spec("key_set_expiry", {})
        texts = [str(spec.get("title") or ""), str(spec.get("description") or ""), str(spec.get("summary") or "")]
        for field in spec.get("fields", []):
            for key in ("label", "placeholder", "help_text"):
                value = field.get(key)
                if value:
                    texts.append(str(value))
        combined = "\n".join(texts)
        self.assertRegex(combined, r"明确", "对话到期表单要写明改期与清空都需明确操作")
        self.assertRegex(
            combined,
            r"(不会自动清空|不会自动置空|不会自动把|不会自动改为)",
            "对话表单要写明原到期不会自动清空",
        )
        self.assertRegex(
            combined,
            r"(改到将来|改到期)[\s\S]{0,30}清空|清空[\s\S]{0,30}(改到将来|改到期)",
            "对话表单要同时说明改到将来与清空两条路径",
        )
        self.assertRegex(combined, r"永不过期")
        self.assertRegex(
            combined,
            r"清空[\s\S]{0,50}(重新可用|恢复可用)|(重新可用|恢复可用)[\s\S]{0,50}清空",
            "对话表单要写明清空为永不过期也会恢复可用",
        )
        self.assertNotIn("留空就是永不过期", combined, "不得把留空简单等同于永不过期而误导已过期预填")

    # ── AC-4：老库、权限、重放与归属不变 ─────────────────────────────────

    async def test_ac4_legacy_and_unrecognized_expiry_capability_fail_closed_zero_change(self):
        # 1) 密钥库缺到期列：页面无到期键、对话预填拒绝、直接提交被网关拒绝、零变化
        with mock.patch.object(main, "KEYS_DB", str(self.keys_legacy)):
            listed = await self.client.get("/api/keys")
            self.assertEqual(listed.status_code, 200, listed.text)
            legacy = {row["id"]: row for row in listed.json()["keys"]}["k-legacy"]
            self.assertNotIn("expires_at", legacy, "缺到期列页面列表无到期项")
            self.assertEqual(legacy["status"], "active")
            detail = await self.client.get("/api/keys/k-legacy")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertNotIn("expires_at", detail.json()["key"], "缺到期列页面详情无到期项")

            rotate_prefill = chat_write.propose("key_rotate", {"id": "k-legacy"})
            self.assertFalse(rotate_prefill["ok"], rotate_prefill)
            self.assertIn("到期列", rotate_prefill.get("error", ""), "缺到期列对话轮换预填拒绝并说明原因")
            set_prefill = chat_write.propose("key_set_expiry", {"id": "k-legacy"})
            self.assertFalse(set_prefill["ok"], set_prefill)
            self.assertIn("到期列", set_prefill.get("error", ""), "缺到期列对话改到期预填拒绝并说明原因")

            before_legacy = self._state(self.keys_legacy)
            for op in (
                {"op": "key.set_expiry", "id": "k-legacy", "expires_at": LATER_Z},
                {"op": "key.create", "user_id": "u-on", "organization_id": "o-on", "expires_at": LATER_Z},
            ):
                with self.subTest(op=op["op"]):
                    plan = await self._plan([op])
                    self.assertEqual(plan.status_code, 200, plan.text)
                    body = plan.json()
                    self.assertEqual(body["exit_code"], 2, body)
                    self.assertIs(body["report"]["ok"], False)
                    errors = "；".join(body["report"].get("errors", []))
                    self.assertIn("virtual_keys.expires_at", errors, "被拒要指名缺的列")
                    self.assertIsNone(body.get("change_token"))
                    self.assertEqual(main._plans, {})
            self.assertEqual(self._state(self.keys_legacy), before_legacy, "缺到期列写入零变化")

        # 2) 列存在但网关未认（或结构报告取不到按未识别）：计划门禁 422，零变化
        self.run_admin_calls.clear()
        before = self._state()
        self.gateway_sees_expiry = False
        rotation = self._rotation_ops(before["k-team-proj"])
        for ops in (
            [{"op": "key.set_expiry", "id": "k-active", "expires_at": LATER_Z}],
            [{"op": "key.set_expiry", "id": "k-active", "expires_at": None}],
            rotation,
        ):
            with self.subTest(case="gateway_unseen", op=ops[0]["op"]):
                plan = await self._plan(ops)
                self.assertEqual(plan.status_code, 422, plan.text)
                body = plan.json()
                self.assertEqual(body.get("error"), "expiry_column_not_seen_by_gateway")
                detail_text = str(body.get("detail") or "")
                self.assertIn("expires_at", detail_text)
                self.assertIn("不会生效", detail_text)
                self.assertIn("重启网关", detail_text)
                self.assertIsNone(body.get("change_token"))
                self.assertNotIn("secret", body)
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [], "网关未认到期能力不得进入网关计划")
        self.assertEqual(self._state(), before, "网关未认到期能力零变化")

    async def test_ac4_unmigrated_store_rejects_rotation_prefill_plan_and_keeps_zero_change(self):
        with mock.patch.object(main, "KEYS_DB", str(self.keys_unmigrated)):
            # 页面/对话读入口失败关闭，提示先迁移
            listed = await self.client.get("/api/keys")
            self.assertEqual(listed.status_code, 503, listed.text)
            body = listed.json()
            self.assertEqual(body.get("error"), "identity_model_not_ready")
            self.assertIn("migrate", str(body.get("detail") or ""))
            detail = await self.client.get("/api/keys/k-old")
            self.assertEqual(detail.status_code, 503, detail.text)
            self.assertEqual(detail.json().get("error"), "identity_model_not_ready")

            # 对话轮换预填拒绝并提示先完成迁移
            prefill = chat_write.propose("key_rotate", {"id": "k-old"})
            self.assertFalse(prefill["ok"], "未完成新身份模型迁移的老库不得产出可提交轮换表单")
            self.assertTrue(
                any(word in str(prefill.get("error") or "") for word in ("迁移", "migrate", "新身份模型")),
                prefill,
            )

            # 直接提交轮换：计划经网关拒绝并提示先迁移，零变化
            before_raw = self._state(self.keys_unmigrated)
            old = before_raw["k-old"]
            ops = self._rotation_ops(old)
            self.run_admin_calls.clear()
            plan = await self._plan(ops, reason="AC-4 未迁移老库轮换")
            self.assertEqual(plan.status_code, 200, plan.text)
            plan_body = plan.json()
            self.assertEqual(plan_body["exit_code"], 2, plan_body)
            self.assertIs(plan_body["report"]["ok"], False)
            errors = "；".join(plan_body["report"].get("errors", []))
            self.assertTrue(
                any(word in errors for word in ("迁移", "migrate", "新身份模型")),
                "拒绝原因要提示先完成迁移：" + errors,
            )
            self.assertIsNone(plan_body.get("change_token"))
            self.assertEqual(main._plans, {})
            self.assertEqual(self._state(self.keys_unmigrated), before_raw, "未迁移老库轮换零变化")

    async def test_ac4_replay_rotation_change_does_not_reissue_change_expiry_or_add_audit(self):
        before = self._state()
        old = before["k-team-proj"]
        ops = self._rotation_ops(old)
        plan = await self._plan(ops, reason="AC-4 轮换重放")
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token, plan.text)
        proof = (await self._reauth(token, PASSWORD)).json()["reauth_token"]
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["secret"], PLAINTEXT_SENTINEL)
        state_after = self._state()
        old_expires_after = state_after["k-team-proj"]["expires_at"]
        events_after = self._write_confirm_events()
        audit_count = len(events_after)
        calls_after = len(self.run_admin_calls)

        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(replay.json()["error"], "change_token_used")
        self.assertNotIn(PLAINTEXT_SENTINEL, replay.text, "重放不返回明文")
        self.assertEqual(self._state(), state_after, "重放不重复签发、不再改旧到期")
        self.assertEqual(self._state()["k-team-proj"]["expires_at"], old_expires_after)
        self.assertEqual(len(self._write_confirm_events()), audit_count, "重放不增审计")
        self.assertEqual(len(self.run_admin_calls), calls_after, "重放不再调用网关")

    async def test_ac4_permission_scope_and_expiry_edit_preserve_ownership_and_defaults(self):
        # 独立改期/清空只改到期，不改归属与默认归属（页面与对话共用 key.set_expiry）
        before = self._state()["k-team-proj"]
        _, _, _, set_applied = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-team-proj", "expires_at": LATER_Z}],
            reason="AC-4 改期不改归属",
        )
        self.assertEqual(set_applied.status_code, 200, set_applied.text)
        after_set = self._state()["k-team-proj"]
        self.assertEqual(
            {k: v for k, v in after_set.items() if k != "expires_at"},
            {k: v for k, v in before.items() if k != "expires_at"},
            "独立改期不改归属与默认归属",
        )
        _, _, _, clear_applied = await self._plan_and_apply(
            [{"op": "key.set_expiry", "id": "k-team-proj", "expires_at": None}],
            reason="AC-4 清空不改归属",
        )
        self.assertEqual(clear_applied.status_code, 200, clear_applied.text)
        after_clear = self._state()["k-team-proj"]
        self.assertIsNone(after_clear["expires_at"])
        self.assertEqual(
            {k: v for k, v in after_clear.items() if k != "expires_at"},
            {k: v for k, v in before.items() if k != "expires_at"},
            "清空不改归属与默认归属",
        )

        # 无权限/跨范围账号：轮换与改期入口被拒且零变化、无明文
        state_now = self._state()
        self.ctx = self._ctx(self.ops_id, "ops")
        for ops in (
            self._rotation_ops(state_now["k-team-proj"]),
            [{"op": "key.set_expiry", "id": "k-team-proj", "expires_at": None}],
        ):
            with self.subTest(role="ops", op=ops[0]["op"]):
                denied = await self._plan(ops)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["error"], "forbidden")
                self.assertNotIn(PLAINTEXT_SENTINEL, denied.text)
        self.assertEqual(self._state(), state_now)

        self.ctx = self._ctx(self.ext_id, "ext")
        for ops in (
            self._rotation_ops(state_now["k-other"]),
            [{"op": "key.set_expiry", "id": "k-other", "expires_at": LATER_Z}],
        ):
            with self.subTest(role="org_admin", op=ops[0]["op"]):
                denied = await self._plan(ops)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["error"], "forbidden")
        self.assertEqual(self._state(), state_now)


if __name__ == "__main__":
    unittest.main()
