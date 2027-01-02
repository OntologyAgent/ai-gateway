"""议题 #207：轮换密钥（测试方案 docs/test/207-密钥轮换.md）。

只写测试、测试夹具与按网关契约的模拟(Mock)，不改实现。覆盖 AC-1~AC-4 与 G1~G5 的管理面、
对话预填、表单校验、状态层与变更链路可测部分：
- AC-1：页面/对话共用的轮换计划（key.create + key.set_expiry 两条改动、影响面、不重载、二次验证、
  取消与缺/错二次验证零变化、成功审计两条改前改后且无明文、重放同令牌 422）、禁止状态入口拦截与
  直接提交按两条既有 op 规则的边界（网关未认到期能力/老库缺列拒绝零变化）；
- AC-2：G1 对话预填充改用 key_status 同一状态判定（非 active 不出表单并给中文原因，保留既有三类措辞，
  补齐到期写法无效与归属类状态，老身份模型/缺列失败关闭）；G2 宽限期必填与范围校验；
  G4 帮助与提示文案；对话与页面同源操作与明文一次性；
- AC-3：宽限期截止规则在状态层的落点（原到期更晚设截止、更早不延长仍列同值改动、永不过期设截止、
  到点含恰好相等失效、失败原子性回滚、旧密钥归属与默认归属不变、新密钥立即可用且明文仅首次顶层一次）；
  宽限期计算纯函数与数据面精确到点由前端纯函数单测与既有 Rust 用例守卫；
- AC-4：重放沿用 #249（同令牌 422 change_token_used 无明文无变化，网关同哈希重放/异哈希冲突/补完由
  既有 Rust 用例守卫）、无权限/跨范围 403 零变化、老库/未认到期能力/旧身份模型失败关闭、取消与缺错
  二次验证零变化、哨兵证据脱敏。

时间全部相对当前 UTC 生成（now±窗口），不写死绝对日期；所有明文/哈希/口令均为明显测试哨兵；
临时 SQLite 由 TemporaryDirectory 清理；不读取 .local/ 或 keys/，不打印任何真实密钥。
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
from server.chat import tools as chat_tools
from server.chat import validation as chat_validation
from server.chat import write as chat_write
from server.core import key_status as key_status_mod
from server.system import change_flow

PASSWORD = "StrongPassw0rd!207"
WRONG_PASSWORD = "WrongPassw0rd!207"
# 明显测试哨兵：不是真实密钥，只用于明文出现次数与零泄露断言。
PLAINTEXT_SENTINEL = "agw-207-sentinel-" + "s" * 48
HASH_PREFIX = "H207-SENTINEL-"
ROTATE_NOTE = "轮换自 k-active"


def _utc(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_utc_z(value: str) -> str:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── 临时库夹具 ──────────────────────────────────────────────────────────────

_IDENTITY_TABLES = """
CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT,
    name TEXT, enabled INTEGER, status TEXT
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
    id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER,
    kill_switch INTEGER NOT NULL DEFAULT 0
);
"""


def _keys_db(
    path: Path,
    *,
    with_expiry_column: bool = True,
    old_identity_model: bool = False,
    future: str,
    short: str,
    past: str,
) -> None:
    conn = sqlite3.connect(path)
    if old_identity_model:
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT, enabled INTEGER, key_prefix TEXT,
                expires_at TEXT, user_id TEXT, organization_id TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO organizations VALUES ('o-on','internal',1,'研发部')"
        )
        conn.execute(
            "INSERT INTO virtual_keys VALUES ('k-old-model','t1',1,'agw-old',?,'u-on','o-on')",
            (future,),
        )
        conn.commit()
        conn.close()
        return

    expires_col = "expires_at TEXT," if with_expiry_column else ""
    conn.executescript(
        _IDENTITY_TABLES
        + f"""
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
            default_tool_id TEXT, {expires_col}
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
        INSERT INTO users VALUES ('u-offm','t1','internal','carol','Carol','Carol',1,'active');
        INSERT INTO users VALUES ('u-noteam','t1','internal','dave','Dave','Dave',1,'active');
        INSERT INTO users VALUES ('u-other','t1','internal','erin','Erin','Erin',1,'active');
        INSERT INTO organization_memberships VALUES ('u-on','o-on','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-off','o-on','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-offm','o-on','org_member',0);
        INSERT INTO organization_memberships VALUES ('u-noteam','o-on','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-other','o-other','org_member',1);
        INSERT INTO teams VALUES ('tm-on','t1','o-on','团队一','team-one','研发团队',1);
        INSERT INTO teams VALUES ('tm-off','t1','o-on','停用团队','team-off','停用',0);
        INSERT INTO teams VALUES ('tm-other','t1','o-other','团队二','team-two','外部',1);
        INSERT INTO team_memberships VALUES ('tm-on','u-on','admin',1);
        INSERT INTO team_memberships VALUES ('tm-on','u-off','admin',1);
        -- #250：k-team-off 要命中 team_disabled，须先通过团队成员关系这一环（顺序同网关 validate_chain）
        INSERT INTO team_memberships VALUES ('tm-off','u-on','admin',1);
        INSERT INTO projects VALUES ('p-on','t1','tm-on','proj-one','项目一','研发项目',1);
        INSERT INTO projects VALUES ('p-off','t1','tm-on','proj-off','停用项目','停用',0);
        INSERT INTO projects VALUES ('p-rot','t1','tm-on','proj-rot','轮换项目','轮换',1);
        INSERT INTO agents VALUES ('a-off','t1','停用 Agent',0,0);
        """
    )
    if with_expiry_column:
        rows = [
            # id, hash, enabled, expires, prefix, blocked, is_sa, user, org, team, project, agent, defaults(proj,app,tool)
            ("k-active", "A", 1, future, "agw-act", 0, 0, "u-on", "o-on", "tm-on", "p-on", None, ("p-on", "app-on", "tool-on")),
            ("k-null", "N", 1, None, "agw-nul", 0, 0, "u-on", "o-on", None, None, None, (None, None, None)),
            ("k-short", "S", 1, short, "agw-sho", 0, 0, "u-on", "o-on", None, None, None, (None, None, None)),
            ("k-expired", "E", 1, past, "agw-exp", 0, 0, "u-on", "o-on", None, None, None, (None, None, None)),
            ("k-revoked", "R", 0, future, "agw-rev", 0, 0, "u-on", "o-on", None, None, None, (None, None, None)),
            ("k-blocked", "B", 1, future, "agw-blk", 1, 0, "u-on", "o-on", None, None, None, (None, None, None)),
            ("k-invalid", "I", 1, "not-a-time", "agw-inv", 0, 0, "u-on", "o-on", None, None, None, (None, None, None)),
            ("k-user-off", "U", 1, future, "agw-usr", 0, 0, "u-off", "o-on", None, None, None, (None, None, None)),
            ("k-user-missing", "M", 1, future, "agw-ums", 0, 0, "u-ghost", "o-on", None, None, None, (None, None, None)),
            ("k-team-off", "T", 1, future, "agw-tmo", 0, 0, "u-on", "o-on", "tm-off", None, None, (None, None, None)),
            ("k-project-off", "P", 1, future, "agw-pjo", 0, 0, "u-on", "o-on", "tm-on", "p-off", None, (None, None, None)),
            ("k-agent-off", "G", 1, future, "agw-age", 0, 0, None, "o-on", "tm-on", None, "a-off", (None, None, None)),
            ("k-org-member-off", "O", 1, future, "agw-omo", 0, 0, "u-offm", "o-on", None, None, None, (None, None, None)),
            ("k-team-member-missing", "K", 1, future, "agw-tmm", 0, 0, "u-noteam", "o-on", "tm-on", None, None, (None, None, None)),
            ("k-owner-missing", "W", 1, future, "agw-own", 0, 0, None, "o-on", None, None, None, (None, None, None)),
            ("k-sa-invalid", "X", 1, future, "agw-sai", 0, 1, None, "o-on", None, None, None, (None, None, None)),
            ("k-other", "Z", 1, future, "agw-oth", 0, 0, "u-other", "o-other", "tm-other", None, None, (None, None, None)),
        ]
        for (
            key_id, tag, enabled, expires, prefix, blocked, is_sa,
            user_id, org_id, team_id, project_id, agent_id, defaults,
        ) in rows:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, "
                "created_at, note, allowed_models, blocked, key_alias, user_id, organization_id, "
                "team_id, project_id, agent_id, is_service_account, metadata, default_project_id, "
                "default_application_id, default_tool_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key_id, "t1", HASH_PREFIX + tag, enabled, expires, prefix,
                    _utc(-timedelta(days=1)), "", None, blocked, "",
                    user_id, org_id, team_id, project_id, agent_id, is_sa, None,
                    defaults[0], defaults[1], defaults[2],
                ),
            )
    else:
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, created_at, note, "
            "allowed_models, blocked, key_alias, user_id, organization_id, team_id, project_id, agent_id, "
            "is_service_account, metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "k-legacy", "t1", HASH_PREFIX + "L", 1, "agw-leg", _utc(-timedelta(days=1)),
                "", None, 0, "", "u-on", "o-on", "tm-on", None, None, 0, None,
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


def _columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _has_expiry_column(path: Path) -> bool:
    return "expires_at" in _columns(path, "virtual_keys")


def _has_table(path: Path, table: str) -> bool:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _report_row(conn: sqlite3.Connection, key_id: str) -> dict | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, enabled, expires_at, key_prefix, blocked, user_id, organization_id, team_id, "
        "project_id, agent_id, is_service_account, default_project_id, default_application_id, "
        "default_tool_id, note, created_at FROM virtual_keys WHERE id = ?",
        (key_id,),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out.pop("id", None)
    out["enabled"] = bool(out["enabled"])
    out["blocked"] = bool(out["blocked"])
    out["is_service_account"] = bool(out["is_service_account"])
    return out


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


def _insert_audit(registry: Path, doc: dict, changes: list[dict]) -> None:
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
            hashlib.sha256(json.dumps(doc.get("ops"), sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
            _utc(timedelta(0)),
            doc.get("actor"),
            doc.get("source_ip"),
            doc.get("reason"),
            json.dumps(doc.get("ops") or [], ensure_ascii=False),
            "applied",
            "key",
            org_id,
            "",
            json.dumps(_audit_changes(changes), ensure_ascii=False),
        ),
    )
    conn.commit()
    conn.close()


class KeyRotationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.keys_legacy = root / "keys-legacy.db"
        self.keys_old_model = root / "keys-old-model.db"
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

        self.future = _utc(timedelta(days=30))
        self.short = _utc(timedelta(hours=1))
        self.past = _utc(-timedelta(days=1))
        _keys_db(
            self.keys,
            with_expiry_column=True,
            future=self.future,
            short=self.short,
            past=self.past,
        )
        _keys_db(
            self.keys_legacy,
            with_expiry_column=False,
            future=self.future,
            short=self.short,
            past=self.past,
        )
        _keys_db(
            self.keys_old_model,
            old_identity_model=True,
            future=self.future,
            short=self.short,
            past=self.past,
        )
        for path in (self.keys, self.keys_legacy):
            conn = sqlite3.connect(path)
            # 绑定范围账号：组织管理员绑定 o-on。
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
        self.gateway_sees_expiry = True
        self.fail_apply_after_first = False
        self.run_admin_calls: list[dict] = []
        self.apply_docs: list[dict] = []
        self.reload_calls: list[str] = []

        async def fake_gateway_reload():
            self.reload_calls.append("reload")
            return {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

        async def fake_gateway_sees_expiry():
            return self.gateway_sees_expiry

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.run_admin_calls.append(
                {"doc": json.loads(json.dumps(doc, ensure_ascii=False)), "plan_only": plan_only}
            )
            keys_path = Path(main.KEYS_DB)
            ops = [op for op in doc.get("ops", []) if isinstance(op, dict)]
            if not (_has_table(keys_path, "users") and _has_table(keys_path, "organizations")):
                report = {
                    "ok": False,
                    "errors": ["身份库缺少新身份模型表，先运行 admin migrate --keys <path> 补齐"],
                    "changes": [],
                    "reload_required": False,
                }
                return (2, report, "exit 2", None)
            if not _has_expiry_column(keys_path) and any(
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
                return (2, report, "exit 2", None)

            changes: list[dict] = []
            errors: list[str] = []
            updates: list[tuple[str | None, str]] = []
            secret = None
            conn = sqlite3.connect(keys_path, isolation_level=None)
            try:
                for op in ops:
                    name = op.get("op")
                    if name == "key.create":
                        key_id = str(op.get("id") or ("k-new-" + str(doc.get("change_id") or "x")[-8:]))
                        expires = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                        after = {
                            "id": key_id,
                            "tenant_id": "t1",
                            "enabled": True,
                            "expires_at": expires,
                            "key_prefix": "agw-new",
                            "created_at": _utc(timedelta(0)),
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
                        before = _report_row(conn, key_id)
                        if before is None:
                            errors.append("密钥不存在：" + key_id)
                            changes.append(
                                {"op": "key.set_expiry", "id": key_id, "before": None, "after": None}
                            )
                            continue
                        normalized = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                        after = {**before, "expires_at": normalized}
                        changes.append(
                            {"op": "key.set_expiry", "id": key_id, "before": before, "after": after}
                        )
                        updates.append((normalized, key_id))
                    else:
                        errors.append("未支持的测试操作：" + str(name))
                if errors:
                    return (
                        2,
                        {"ok": False, "errors": errors, "changes": changes, "reload_required": False},
                        "exit 2",
                        None,
                    )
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
                        if change["op"] != "key.create":
                            continue
                        after = change["after"]
                        key_hash = hashlib.sha256(
                            (PLAINTEXT_SENTINEL + after["id"]).encode()
                        ).hexdigest()
                        conn.execute(
                            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, "
                            "key_prefix, created_at, note, allowed_models, blocked, key_alias, user_id, "
                            "organization_id, team_id, project_id, agent_id, is_service_account, metadata, "
                            "default_project_id, default_application_id, default_tool_id) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                after["id"], "t1", key_hash, 1, after["expires_at"], after["key_prefix"],
                                after["created_at"], after["note"], None, 0, "",
                                after["user_id"], after["organization_id"], after["team_id"],
                                after["project_id"], after["agent_id"],
                                1 if after["is_service_account"] else 0, None,
                                after["default_project_id"], after["default_application_id"],
                                after["default_tool_id"],
                            ),
                        )
                        if secret is None:
                            secret = PLAINTEXT_SENTINEL
                        if self.fail_apply_after_first:
                            raise sqlite3.OperationalError("simulated apply failure")
                    for normalized, key_id in updates:
                        conn.execute(
                            "UPDATE virtual_keys SET expires_at = ? WHERE id = ?", (normalized, key_id)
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
                conn.close()
            self.apply_docs.append(json.loads(json.dumps(doc, ensure_ascii=False)))
            _insert_audit(self.registry, doc, changes)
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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.perm.get_role(account_id or self.root_id)),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_gateway_sees_expiry", side_effect=fake_gateway_sees_expiry),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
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

    # ── 助手 ────────────────────────────────────────────────────────────────

    def _ctx(self, account_id: str, login_name: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login_name,
            "display_name": login_name,
            "kind": "external" if account_id == self.ext_id else "internal",
            "session_id": "sess-207",
        }

    def _use_account(self, account_id: str, login_name: str) -> None:
        self.ctx = {
            "account_id": account_id,
            "login_name": login_name,
            "display_name": login_name,
            "kind": "external" if account_id != self.root_id and account_id != self.ops_id else "internal",
            "session_id": "sess-207",
        }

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
                    "default_application_id", "default_tool_id", "is_service_account",
                )
                if column in cols
            ]
            rows = conn.execute("SELECT " + ", ".join(wanted) + " FROM virtual_keys ORDER BY id").fetchall()
            return [tuple(row) for row in rows]
        finally:
            conn.close()

    def _row(self, key_id: str) -> dict | None:
        conn = sqlite3.connect(Path(main.KEYS_DB))
        try:
            return _report_row(conn, key_id)
        finally:
            conn.close()

    def _set_expiry(self, key_id: str, value: str | None) -> None:
        conn = sqlite3.connect(Path(main.KEYS_DB))
        conn.execute("UPDATE virtual_keys SET expires_at = ? WHERE id = ?", (value, key_id))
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

    def _rotate_ops(self, old_id: str = "k-active", until: str | None = None, **overrides) -> list[dict]:
        until = until or _utc(timedelta(hours=72))
        create = {
            "op": "key.create",
            "id": "k-rotated-new",
            "user_id": "u-on",
            "organization_id": "o-on",
            "team_id": "tm-on",
            "project_id": "p-on",
            "application_id": "app-on",
            "tool_id": "tool-on",
            "note": "轮换自 " + old_id,
        }
        create.update(overrides)
        return [create, {"op": "key.set_expiry", "id": old_id, "expires_at": until}]

    async def _plan(self, ops: list[dict], *, reason: str = "207 轮换测试", form: dict | None = None):
        payload: dict = {"ops": ops, "reason": reason}
        if form is not None:
            payload["form"] = form
        return await self.client.post("/api/change/plan", json=payload)

    async def _reauth(self, change_token: str, password: str):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": password}
        )

    async def _apply(self, change_token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": change_token}, headers=headers
        )

    async def _plan_and_apply(self, ops: list[dict], *, password: str = PASSWORD, reason: str = "207 轮换测试"):
        planned = await self._plan(ops, reason=reason)
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body["change_token"]
        self.assertTrue(token)
        reauthed = await self._reauth(token, password)
        self.assertEqual(reauthed.status_code, 200, reauthed.text)
        return await self._apply(token, reauthed.json()["reauth_token"]), token

    def _assert_redacted(self, text: str, label: str) -> None:
        self.assertNotIn(PLAINTEXT_SENTINEL, text, label + " 不得出现测试明文")
        self.assertNotIn(HASH_PREFIX, text, label + " 不得出现密钥哈希哨兵")
        self.assertNotIn(PASSWORD, text, label + " 不得出现当前账号口令")

    # ── G1：对话预填充与页面同口径的状态门槛 ─────────────────────────────────

    async def test_g1_chat_prefill_uses_key_status_and_rejects_non_active_states(self) -> None:
        self.assertEqual(chat_write.WRITE_KINDS["key_rotate"]["op"], "key.rotate")
        active = chat_write.propose("key_rotate", {"id": "k-active"})
        self.assertTrue(active["ok"], active)
        self.assertEqual(active["prefill"]["grace_hours"], "72")
        self.assertEqual(active["prefill"]["id"], "k-active")
        self.assertEqual(active["prefill"]["user_id"], "u-on")
        self.assertEqual(active["prefill"]["organization_id"], "o-on")
        self.assertEqual(active["prefill"]["old_expires_at"], self.future)
        self.assertEqual(active["prefill"]["project_id"], "p-on")
        self.assertEqual(active["prefill"]["application_id"], "app-on")
        self.assertEqual(active["prefill"]["tool_id"], "tool-on")
        for hidden in ("id", "user_id", "team_id", "organization_id", "old_expires_at", "service_account"):
            self.assertIn(hidden, active["defaults"], "轮换必需隐藏字段应进 defaults")
        self.assertTrue(active["form"]["fields"], "active 密钥应产出可提交表单")

        # 既有三类措辞保留；新增到期写法无效与归属类状态用中文原因（单一来源 STATUS_TEXT）。
        cases = [
            ("k-revoked", "已停用或吊销"),
            ("k-blocked", "临时封禁"),
            ("k-expired", "已经过期"),
            ("k-invalid", chat_tools.STATUS_TEXT["expiry_invalid"]),
            ("k-user-off", chat_tools.STATUS_TEXT["user_disabled"]),
            ("k-user-missing", chat_tools.STATUS_TEXT["user_missing"]),
            ("k-team-off", chat_tools.STATUS_TEXT["team_disabled"]),
            ("k-project-off", chat_tools.STATUS_TEXT["project_disabled"]),
            ("k-agent-off", chat_tools.STATUS_TEXT["agent_disabled"]),
            ("k-org-member-off", chat_tools.STATUS_TEXT["org_member_disabled"]),
            ("k-team-member-missing", chat_tools.STATUS_TEXT["team_member_missing"]),
            ("k-owner-missing", chat_tools.STATUS_TEXT["key_owner_missing"]),
            ("k-sa-invalid", chat_tools.STATUS_TEXT["service_account_invalid"]),
        ]
        before = self._snapshot()
        for key_id, reason in cases:
            with self.subTest(key_id=key_id):
                proposed = chat_write.propose("key_rotate", {"id": key_id})
                self.assertFalse(proposed.get("ok"), proposed)
                self.assertNotIn("form", proposed, "非 active 不产出可提交表单")
                self.assertEqual(proposed.get("defaults", {}), {}, "非 active 不产出隐藏默认值")
                error = str(proposed.get("error") or "")
                self.assertIn(reason, error, "中文状态原因缺失")
        self.assertEqual(self._snapshot(), before, "预填充只读，不写库")

    async def test_g1_chat_prefill_fails_closed_on_legacy_column_and_old_identity_model(self) -> None:
        with mock.patch.object(main, "KEYS_DB", str(self.keys_legacy)):
            legacy = chat_write.propose("key_rotate", {"id": "k-legacy"})
            self.assertFalse(legacy.get("ok"), legacy)
            error = str(legacy.get("error") or "")
            self.assertIn("到期", error)
            self.assertTrue("列" in error or "expires_at" in error, error)
            self.assertTrue("迁移" in error or "补" in error or "admin migrate" in error, error)
            before = self._snapshot(self.keys_legacy)
            listed = await self.client.get("/api/keys")
            self.assertEqual(listed.status_code, 200, listed.text)
            legacy_row = {row["id"]: row for row in listed.json()["keys"]}["k-legacy"]
            self.assertNotIn("expires_at", legacy_row)
            self.assertEqual(self._snapshot(self.keys_legacy), before)

        with mock.patch.object(main, "KEYS_DB", str(self.keys_old_model)):
            old_model = chat_write.propose("key_rotate", {"id": "k-old-model"})
            self.assertFalse(old_model.get("ok"), old_model)
            error = str(old_model.get("error") or "")
            self.assertTrue(
                "admin migrate" in error or "迁移" in error,
                "旧身份模型应失败关闭并提示迁移：" + error,
            )
            self.assertTrue("身份模型" in error or "表" in error, error)
            listed = await self.client.get("/api/keys")
            self.assertEqual(listed.status_code, 503, listed.text)
            self.assertEqual(listed.json().get("error"), "identity_model_not_ready")

    # ── G2：对话宽限期必填与范围校验 ─────────────────────────────────────────

    async def test_g2_grace_hours_validation_required_range_and_decimals(self) -> None:
        self.assertEqual(chat_write.propose("key_rotate", {"id": "k-active"})["prefill"]["grace_hours"], "72")
        for raw in ("0.5", "12.5", "8760", 8760, 0.5, "72"):
            with self.subTest(valid=raw):
                fields = {
                    item["field"]
                    for item in chat_validation.validate_detailed(
                        "key_rotate", {"grace_hours": raw}, chat_write.WRITE_KINDS
                    )
                }
                self.assertNotIn("grace_hours", fields, f"合法宽限期被拒：{raw}")
        for raw in ("", "   ", None, "abc", "0", "0.0", "-1", "8761", "NaN", "inf"):
            with self.subTest(invalid=raw):
                errors = chat_validation.validate_detailed(
                    "key_rotate", {"grace_hours": raw}, chat_write.WRITE_KINDS
                )
                grace_errors = [item for item in errors if item.get("field") == "grace_hours"]
                self.assertTrue(grace_errors, f"非法宽限期未被拒：{raw!r} -> {errors}")
                self.assertTrue(grace_errors[0].get("message"), errors)

        # 表单提交校验：空/0/负数/超限/非数字 422 且不写库；0.5/12.5/8760 合法进入预览。
        ops = self._rotate_ops("k-active", _utc(timedelta(hours=72)))
        before = self._snapshot()
        self.run_admin_calls.clear()
        for raw in ("", "  ", "0", "-1", "8761", "abc"):
            with self.subTest(form_invalid=raw):
                planned = await self._plan(
                    ops, form={"kind": "key_rotate", "values": {"id": "k-active", "grace_hours": raw}}
                )
                self.assertEqual(planned.status_code, 422, planned.text)
                body = planned.json()
                self.assertEqual(body.get("error"), "form_validation_failed", body)
                self.assertTrue(
                    any(item.get("field") == "grace_hours" for item in body.get("errors", [])), body
                )
                self.assertIsNone(body.get("change_token"))
        self.assertEqual(main._plans, {}, "非法宽限期不得写入计划表")
        self.assertEqual(self.run_admin_calls, [], "非法宽限期不得进入网关计划")
        self.assertEqual(self._snapshot(), before, "非法宽限期不得落库")

        for raw in ("0.5", "12.5", "8760"):
            with self.subTest(form_valid=raw):
                planned = await self._plan(
                    ops, form={"kind": "key_rotate", "values": {"id": "k-active", "grace_hours": raw}}
                )
                self.assertEqual(planned.status_code, 200, planned.text)
                self.assertTrue(planned.json().get("change_token"))

    # ── G4：原到期更早保持原到期不延长的提示文案 ─────────────────────────────

    async def test_g4_chat_form_help_and_rotate_copy_include_no_extension_hint(self) -> None:
        fields = {field["name"]: field for field in chat_write.form_fields("key_rotate")}
        grace = fields["grace_hours"]
        help_text = str(grace.get("help") or "")
        for phrase in ("原到期更早", "保持原到期", "不延长", "8760", "小数", "72"):
            self.assertIn(phrase, help_text, "轮换宽限期帮助文案缺：" + phrase)
        self.assertNotIn("\n", help_text)
        proposed = chat_write.propose("key_rotate", {"id": "k-active"})
        form_grace = next(item for item in proposed["form"]["fields"] if item["name"] == "grace_hours")
        self.assertIn("原到期更早", str(form_grace.get("help") or ""))

    # ── AC-1：页面轮换链路、预览两条改动、二次验证、取消与审计 ───────────────

    async def test_ac1_rotate_plan_preview_confirm_cancel_reauth_apply_audit_and_no_reload(self) -> None:
        until = _utc(timedelta(hours=72))
        ops = self._rotate_ops("k-active", until)
        before = self._snapshot()
        audit_before = len(self._audit_rows())

        planned = await self._plan(ops, reason="AC-1 页面轮换")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "轮换预览")
        body = planned.json()
        report = body["report"]
        self.assertTrue(report["ok"], body)
        self.assertEqual(len(report["changes"]), 2, "预览恰含两条改动")
        self.assertEqual([change["op"] for change in report["changes"]], ["key.create", "key.set_expiry"])
        self.assertEqual(report["changes"][0]["id"], "k-rotated-new")
        self.assertEqual(report["changes"][0]["before"], None)
        self.assertEqual(report["changes"][0]["after"]["user_id"], "u-on")
        self.assertEqual(report["changes"][0]["after"]["default_project_id"], "p-on")
        self.assertEqual(report["changes"][0]["after"]["default_application_id"], "app-on")
        self.assertEqual(report["changes"][0]["after"]["default_tool_id"], "tool-on")
        self.assertNotIn("secret", report["changes"][0], "预览不得带明文")
        self.assertEqual(report["changes"][1]["before"]["expires_at"], self.future)
        self.assertEqual(report["changes"][1]["after"]["expires_at"], until)
        self.assertIs(report["reload_required"], False, "身份库改动不重载")
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["key.create", "key.set_expiry"], "两条均在敏感操作清单")
        token = body["change_token"]
        self.assertTrue(token)

        impact = body["impact"]
        self.assertTrue(impact["available"], impact)
        self.assertEqual([item["op"] for item in impact["key_ops"]], ["key.create", "key.set_expiry"])
        self.assertIn({"org_id": "o-on"}, impact["organizations"])
        self.assertEqual(impact["keys"], 2)
        confirm = body["confirm"]
        self.assertTrue(confirm["confirmable"], confirm)
        self.assertEqual(confirm["reload"], "不需要重载")
        self.assertIn("key.create", confirm["what"])
        self.assertIn("key.set_expiry", confirm["what"])
        self.assertIn("2 条", confirm["what"])
        self.assertIn("身份库", confirm["model_groups"])

        # 预览与取消（只预览不应用）零变化，不调用网关写库、不重载。
        self.assertEqual(self._snapshot(), before, "预览/取消零变化")
        self.assertEqual(len(self._audit_rows()), audit_before, "预览不记审计")
        self.assertEqual(len(self.apply_docs), 0)
        self.assertEqual([call["plan_only"] for call in self.run_admin_calls], [True])
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual({row["id"]: row for row in listed.json()["keys"]}["k-active"]["status"], "active")

        # 缺二次验证：403 且零变化、不返回明文。
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self._assert_redacted(missing.text, "缺二次验证响应")
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(len(self.apply_docs), 0)

        # 错二次验证：401 且零变化。
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self._assert_redacted(wrong.text, "错二次验证响应")
        self.assertEqual(self._snapshot(), before)

        # 正确二次验证后应用：落库、不重载、明文仅首次顶层一次、审计两条改前改后无明文。
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        self._assert_redacted(issued.text, "二次验证响应")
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
        self.assertEqual(len(result["report"]["changes"]), 2)
        self.assertEqual(len(self.apply_docs), 1)
        self.assertIn("--keys" if False else "k-active", json.dumps(result["report"]))
        self.assertEqual([op["op"] for op in self.apply_docs[0]["ops"]], ["key.create", "key.set_expiry"])

        old_row = self._row("k-active")
        self.assertEqual(old_row["expires_at"], until, "旧密钥到期调整为宽限截止")
        self.assertTrue(old_row["enabled"])
        new_row = self._row("k-rotated-new")
        self.assertIsNotNone(new_row, "新密钥已落库")
        self.assertTrue(new_row["enabled"])
        self.assertEqual(new_row["user_id"], "u-on")
        self.assertEqual(new_row["note"], ROTATE_NOTE)

        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        self._assert_redacted(listed.text, "密钥列表")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-rotated-new"]["status"], "active", "新密钥立即可用")
        self.assertEqual(rows["k-active"]["status"], "active", "旧密钥宽限期内仍可用")
        self.assertEqual(rows["k-active"]["expires_at"], until)

        # 审计：admin_changes 分类 key、含两条改前改后、不含明文；统一确认审计可查。
        audit = self._audit_rows()
        self.assertEqual(len(audit), audit_before + 1)
        entry = audit[-1]
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["category"], "key")
        self.assertEqual(entry["change_id"], result["change_id"])
        self.assertEqual(
            [op["op"] for op in json.loads(entry["ops_json"])], ["key.create", "key.set_expiry"]
        )
        audited_changes = json.loads(entry["changes_json"])
        self.assertEqual([item["op"] for item in audited_changes], ["key.create", "key.set_expiry"])
        self.assertEqual(audited_changes[0]["id"], "k-rotated-new")
        self.assertEqual(audited_changes[1]["id"], "k-active")
        self.assertEqual(audited_changes[1]["diff"]["expires_at"], [self.future, until])
        self.assertEqual(audited_changes[0]["diff"]["user_id"], [None, "u-on"])
        self.assertNotIn(PLAINTEXT_SENTINEL, json.dumps(audit, ensure_ascii=False))
        self.assertNotIn("secret", json.dumps(audited_changes, ensure_ascii=False))
        events = self._write_confirm_events()
        self.assertTrue(
            any(item.get("execution_ref") == result["change_id"] for item in events),
            "应用成功应写统一确认审计",
        )
        changes_api = await self.client.get("/api/changes", params={"category": "key"})
        self.assertEqual(changes_api.status_code, 200, changes_api.text)
        self._assert_redacted(changes_api.text, "变更记录")
        self.assertTrue(
            any(row.get("change_id") == result["change_id"] for row in changes_api.json()["changes"]),
            "变更记录应可查本次轮换",
        )

        # 同令牌再次提交：422 change_token_used，无明文、无二次写入、不增审计。
        snapshot_after = self._snapshot()
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(replay.json()["error"], "change_token_used")
        self._assert_redacted(replay.text, "重放响应")
        self.assertEqual(self._snapshot(), snapshot_after, "重放不得再改数据")
        self.assertEqual(len(self._audit_rows()), len(audit), "重放不增审计")
        self.assertEqual(len(self.apply_docs), 1, "重放不得二次调用网关应用")

    async def test_ac1_forbidden_states_entry_blocked_and_direct_submit_follows_existing_rules(self) -> None:
        # 直接提交绕过入口：轮换组合（key.create + key.set_expiry）由 #209 共用轮换前置按旧密钥状态拒绝，
        # 逐字原因与对话预填一致、零变化、不签令牌、不调用网关、不写审计（原「两条 op 各自放行」旧断言同步）。
        until = _utc(timedelta(hours=72))
        before_direct = self._snapshot()
        audit_before_direct = len(self._audit_rows())
        self.run_admin_calls.clear()
        expected_reasons = {
            "k-expired": "这把密钥已经过期（%s），不能轮换" % self.past,
            "k-revoked": "这把密钥已停用或吊销，不能轮换",
            "k-blocked": "这把密钥已被临时封禁，解封后才能轮换",
        }
        for key_id in ("k-expired", "k-revoked", "k-blocked"):
            with self.subTest(direct_submit=key_id):
                proposed = chat_write.propose("key_rotate", {"id": key_id})
                self.assertFalse(proposed.get("ok"), proposed)
                self.assertEqual(proposed.get("error"), expected_reasons[key_id], "原因与对话预填一字不差")
                planned = await self._plan(self._rotate_ops(key_id, until))
                self.assertEqual(planned.status_code, 422, planned.text)
                body = planned.json()
                self.assertEqual(
                    body,
                    {
                        "error": "change_document_rejected",
                        "detail": expected_reasons[key_id],
                        "exit_code": 2,
                    },
                    "直接提交非 active 旧密钥由前置按状态拒绝，原因与对话预填一字不差",
                )
                self.assertIsNone(body.get("change_token"), "被拒计划不得签发确认令牌")
                self.assertEqual(main._plans, {}, "被拒计划不得写入计划表")
                self.assertEqual(self.run_admin_calls, [], "前置拒绝不得调用网关")
                self.assertEqual(self._snapshot(), before_direct, "被拒轮换零变化")
                self.assertEqual(len(self._audit_rows()), audit_before_direct, "前置拒绝不写审计")
        # 清理计划表，避免影响后续零变化断言。
        main._plans.clear()

        before = self._snapshot()
        self.run_admin_calls.clear()
        # 网关启动时未看到到期列：计划门禁 422，零变化。
        self.gateway_sees_expiry = False
        not_seen = await self._plan(self._rotate_ops("k-active", until))
        self.assertEqual(not_seen.status_code, 422, not_seen.text)
        body = not_seen.json()
        self.assertEqual(body["error"], "expiry_column_not_seen_by_gateway")
        detail = str(body.get("detail") or "")
        self.assertIn("expires_at", detail)
        self.assertIn("不会生效", detail)
        self.assertIn("重启网关", detail)
        self.assertIsNone(body.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [], "未识别到期能力不得调用网关计划")
        self.assertEqual(self._snapshot(), before, "未识别到期能力零变化")
        self.gateway_sees_expiry = True

        # 老库缺 expires_at 列：计划阶段被网关拒绝并指名缺列，零变化。
        with mock.patch.object(main, "KEYS_DB", str(self.keys_legacy)):
            snapshot_legacy = self._snapshot(self.keys_legacy)
            legacy = await self._plan(self._rotate_ops("k-legacy", until))
            self.assertEqual(legacy.status_code, 200, legacy.text)
            body = legacy.json()
            self.assertEqual(body.get("exit_code"), 2, body)
            self.assertFalse(body["report"]["ok"])
            errors = "；".join(str(item) for item in body["report"].get("errors", []))
            self.assertIn("virtual_keys.expires_at", errors, "被拒要指名缺的列")
            self.assertIsNone(body.get("change_token"))
            self.assertEqual(main._plans, {})
            self.assertEqual(self._snapshot(self.keys_legacy), snapshot_legacy, "老库缺列零变化")

        # 未完成新身份模型迁移：计划阶段失败关闭零变化。
        with mock.patch.object(main, "KEYS_DB", str(self.keys_old_model)):
            snapshot_old = self._snapshot(self.keys_old_model)
            old_plan = await self._plan(self._rotate_ops("k-old-model", until))
            self.assertEqual(old_plan.status_code, 200, old_plan.text)
            body = old_plan.json()
            self.assertEqual(body.get("exit_code"), 2, body)
            self.assertIsNone(body.get("change_token"))
            errors = "；".join(str(item) for item in body["report"].get("errors", []))
            self.assertTrue("admin migrate" in errors or "迁移" in errors, errors)
            self.assertEqual(self._snapshot(self.keys_old_model), snapshot_old)

    # ── AC-2：对话线与页面同口径、同操作与明文一次性 ─────────────────────────

    async def test_ac2_chat_rotate_form_defaults_and_hidden_fields_match_page(self) -> None:
        proposed = chat_write.propose("key_rotate", {"id": "k-active"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "key.rotate")
        self.assertEqual(proposed["prefill"]["target"], "agw-act…（k-active）")
        self.assertEqual(proposed["prefill"]["note"], ROTATE_NOTE)
        self.assertEqual(proposed["prefill"]["grace_hours"], "72")
        self.assertEqual(proposed["prefill"]["old_expires_at"], self.future)
        self.assertEqual(proposed["prefill"]["service_account"], "0")
        grace = next(field for field in proposed["form"]["fields"] if field["name"] == "grace_hours")
        self.assertEqual(grace["value"], "72")
        self.assertTrue(grace["required"])
        for hidden in ("id", "user_id", "team_id", "organization_id", "old_expires_at", "service_account"):
            self.assertIn(hidden, proposed["defaults"])
            self.assertNotIn(hidden, [field["name"] for field in proposed["form"]["fields"]])
        explicit = chat_write.propose(
            "key_rotate",
            {
                "id": "k-active",
                "grace_hours": 12.5,
                "project_id": "p-rot",
                "application_id": "app-rot",
                "tool_id": "tool-rot",
                "note": "指定备注",
                "new_expires_at": _utc(timedelta(days=45)),
            },
        )
        self.assertTrue(explicit["ok"], explicit)
        self.assertEqual(explicit["prefill"]["grace_hours"], "12.5")
        self.assertEqual(explicit["prefill"]["project_id"], "p-rot")
        self.assertEqual(explicit["prefill"]["application_id"], "app-rot")
        self.assertEqual(explicit["prefill"]["tool_id"], "tool-rot")
        self.assertEqual(explicit["prefill"]["note"], "指定备注")

        # 对话与页面共用同一计划/应用链路：同一 ops 预览两条改动、明文仅首次顶层一次。
        ops = self._rotate_ops(
            "k-active",
            _utc(timedelta(hours=72)),
            project_id="p-rot",
            application_id="app-rot",
            tool_id="tool-rot",
            note="指定备注",
        )
        applied, _token = await self._plan_and_apply(ops, reason="AC-2 对话轮换")
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1)
        self.assertNotIn("secret", json.dumps(applied.json()["report"], ensure_ascii=False))
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-rotated-new"]["status"], "active")
        self.assertEqual(rows["k-rotated-new"]["note"], "指定备注")

    # ── AC-3：新旧密钥生效、到期边界、不延长、失败原子性与归属不变 ───────────

    async def test_ac3_new_key_live_old_key_grace_deadline_and_no_extension(self) -> None:
        until = _utc(timedelta(hours=72))
        old_before = self._row("k-active")

        # 原到期晚于宽限期：旧密钥设到宽限截止；新密钥立即可用、明文仅首次一次。
        applied, _ = await self._plan_and_apply(self._rotate_ops("k-active", until), reason="AC-3 原到期更晚")
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1)
        old_after = self._row("k-active")
        self.assertEqual(old_after["expires_at"], until)
        for field in (
            "enabled", "blocked", "user_id", "organization_id", "team_id", "project_id",
            "agent_id", "is_service_account", "default_project_id", "default_application_id",
            "default_tool_id", "key_prefix",
        ):
            self.assertEqual(
                old_after[field], old_before[field], f"轮换不得修改旧密钥归属/默认归属：{field}"
            )
        new_row = self._row("k-rotated-new")
        self.assertTrue(new_row["enabled"])
        self.assertEqual(new_row["user_id"], old_before["user_id"])
        self.assertEqual(new_row["organization_id"], old_before["organization_id"])
        self.assertEqual(new_row["team_id"], old_before["team_id"])
        self.assertEqual(new_row["project_id"], old_before["project_id"])
        self.assertEqual(new_row["default_project_id"], "p-on")
        self.assertEqual(new_row["default_application_id"], "app-on")
        self.assertEqual(new_row["default_tool_id"], "tool-on")
        self.assertIsNone(new_row["expires_at"], "新密钥留空到期 = 永不过期")

        # 原到期早于宽限期：保持原到期不延长，预览仍列出同值 key.set_expiry。
        short_before = self._row("k-short")
        ops_equal = self._rotate_ops("k-short", self.short, id="k-rotated-short")
        preview = await self._plan(ops_equal, reason="AC-3 原到期更早")
        self.assertEqual(preview.status_code, 200, preview.text)
        change = preview.json()["report"]["changes"][1]
        self.assertEqual(change["op"], "key.set_expiry")
        self.assertEqual(change["before"]["expires_at"], self.short)
        self.assertEqual(change["after"]["expires_at"], self.short, "预览显示保持原到期")
        applied_short, _ = await self._plan_and_apply(ops_equal, reason="AC-3 原到期更早")
        self.assertEqual(applied_short.status_code, 200, applied_short.text)
        self.assertEqual(self._row("k-short")["expires_at"], self.short, "原到期不被延长")
        short_before["expires_at"] = self.short
        self.assertEqual(self._row("k-short"), short_before)
        audit_changes = json.loads(self._audit_rows()[-1]["changes_json"])
        self.assertEqual([item["op"] for item in audit_changes], ["key.create", "key.set_expiry"])
        self.assertEqual(audit_changes[1]["diff"], {}, "同值到期不改动")

        # 原永不过期：轮换后被设宽限截止；新密钥可选填将来到期。
        null_before = self._row("k-null")
        self.assertIsNone(null_before["expires_at"])
        until_null = _utc(timedelta(hours=72))
        new_expiry = _utc(timedelta(days=45))
        applied_null, _ = await self._plan_and_apply(
            self._rotate_ops(
                "k-null",
                until_null,
                id="k-rotated-null",
                expires_at=new_expiry,
            ),
            reason="AC-3 原永不过期",
        )
        self.assertEqual(applied_null.status_code, 200, applied_null.text)
        self.assertEqual(self._row("k-null")["expires_at"], until_null, "永不过期密钥设宽限截止")
        new_null = self._row("k-rotated-null")
        self.assertEqual(new_null["expires_at"], _normalize_utc_z(new_expiry))

        # 失败原子性：第二步失败整单回滚，不留半截新密钥或旧到期变更、不给明文。
        before_atomic = self._snapshot()
        audit_atomic = len(self._audit_rows())
        self.fail_apply_after_first = True
        failed, _ = await self._plan_and_apply(
            self._rotate_ops("k-active", _utc(timedelta(hours=24)), id="k-rotated-fail"),
            reason="AC-3 失败原子性",
        )
        self.fail_apply_after_first = False
        self.assertNotEqual(failed.status_code, 200, failed.text)
        body = failed.json()
        self.assertNotEqual(body.get("exit_code"), 0)
        self.assertNotIn("secret", body)
        self._assert_redacted(failed.text, "失败响应")
        self.assertEqual(self._snapshot(), before_atomic, "失败整单回滚，零变化")
        self.assertEqual(len(self._audit_rows()), audit_atomic, "失败不记已应用审计")
        self.assertEqual(self.reload_calls, [])

    async def test_ac3_key_status_exact_expiry_boundary_and_grace_semantics(self) -> None:
        conn = sqlite3.connect(Path(main.KEYS_DB))
        conn.row_factory = sqlite3.Row
        try:
            maps = main._load_key_status_maps(conn)
        finally:
            conn.close()
        self.assertIsNotNone(maps)
        now_unix = int(datetime.now(timezone.utc).timestamp())
        at_now = datetime.fromtimestamp(now_unix, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        one_second_after = datetime.fromtimestamp(now_unix + 1, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        base = {
            "enabled": 1,
            "blocked": 0,
            "user_id": "u-on",
            "organization_id": "o-on",
            "team_id": None,
            "project_id": None,
            "agent_id": None,
            "is_service_account": 0,
        }
        # 到达宽限截止含恰好相等（now >= expires_at）即失效；差 1 秒仍启用中。
        self.assertEqual(
            key_status_mod._new_model_key_status({**base, "expires_at": at_now}, maps, now_unix),
            "expired",
        )
        self.assertEqual(
            key_status_mod._new_model_key_status(
                {**base, "expires_at": one_second_after}, maps, now_unix
            ),
            "active",
        )
        self.assertEqual(
            key_status_mod._new_model_key_status({**base, "expires_at": None}, maps, now_unix),
            "active",
        )
        self.assertEqual(
            key_status_mod._new_model_key_status(
                {**base, "expires_at": "not-a-time"}, maps, now_unix
            ),
            "expiry_invalid",
        )
        # 列表同口径：到达/越过宽限截止（取当前整秒）即显示已过期。
        self._set_expiry("k-active", at_now)
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-active"]["status"], "expired", "到点含恰好相等即过期")
        self._set_expiry("k-active", self.future)
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-active"]["status"], "active")

    # ── AC-4：权限、跨范围、老库/旧模型、取消与二次验证零变化、脱敏 ────────────

    async def test_ac4_permission_scope_and_cancel_rejections_leave_zero_change(self) -> None:
        until = _utc(timedelta(hours=72))
        before = self._snapshot()
        audit_before = len(self._audit_rows())

        # 无 key.write 权限（运维）：计划入口 403、零变化。
        self._use_account(self.ops_id, "ops")
        self.run_admin_calls.clear()
        denied = await self._plan(self._rotate_ops("k-active", until))
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["error"], "forbidden")
        self.assertIsNone(denied.json().get("change_token"))
        self._assert_redacted(denied.text, "无权限拒绝")
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(len(self._audit_rows()), audit_before)

        # 跨绑定范围的组织管理员（绑定 o-on）：轮到 o-other 的密钥/团队被拒 403、零变化。
        self._use_account(self.ext_id, "ext")
        cross_ops = [
            {
                "op": "key.create",
                "id": "k-cross",
                "team_id": "tm-other",
                "note": "跨范围轮换",
            },
            {"op": "key.set_expiry", "id": "k-other", "expires_at": until},
        ]
        for ops in ([{"op": "key.set_expiry", "id": "k-other", "expires_at": until}], cross_ops):
            with self.subTest(ops=[op["op"] for op in ops]):
                cross = await self._plan(ops)
                self.assertEqual(cross.status_code, 403, cross.text)
                self.assertEqual(cross.json()["error"], "forbidden")
                self.assertIsNone(cross.json().get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(self._snapshot(), before, "跨范围零变化")
        self.assertEqual(len(self._audit_rows()), audit_before)

        # 本范围内的轮换计划可预览（取消零变化）。
        in_scope = await self._plan(self._rotate_ops("k-active", until))
        self.assertEqual(in_scope.status_code, 200, in_scope.text)
        self.assertTrue(in_scope.json().get("change_token"))
        self.assertIsNotNone(self._snapshot())
        self.assertEqual(self._snapshot(), before, "只预览/取消零变化")

        # 跨账号直接应用：平台管理员出计划，运维替交被拒 403、零变化、无明文。
        self._use_account(self.root_id, "root")
        root_plan = await self._plan(self._rotate_ops("k-active", until))
        self.assertEqual(root_plan.status_code, 200, root_plan.text)
        token = root_plan.json()["change_token"]
        self._use_account(self.ops_id, "ops")
        self.run_admin_calls.clear()
        denied_apply = await self._apply(token)
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(denied_apply.json()["error"], "forbidden")
        self._assert_redacted(denied_apply.text, "跨账号应用拒绝")
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(len(self._audit_rows()), audit_before)

        # 取消、缺二次验证、错二次验证零变化（页面/对话共用确认卡）。
        self._use_account(self.root_id, "root")
        planned = await self._plan(self._rotate_ops("k-active", until))
        self.assertEqual(planned.status_code, 200, planned.text)
        plan_token = planned.json()["change_token"]
        self.assertEqual(self._snapshot(), before, "取消零变化")
        missing = await self._apply(plan_token)
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "reauth_required")
        wrong = await self._reauth(plan_token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(len(self._audit_rows()), audit_before)
        self.assertEqual(self.reload_calls, [])

    async def test_ac4_sentinel_plaintext_only_in_first_apply_and_never_in_audit_or_list(self) -> None:
        until = _utc(timedelta(hours=72))
        planned = await self._plan(self._rotate_ops("k-active", until), reason="AC-4 证据脱敏")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "预览响应")
        token = planned.json()["change_token"]
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        self._assert_redacted(issued.text, "二次验证响应")
        applied = await self._apply(token, issued.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.text.count(PLAINTEXT_SENTINEL), 1, "明文只在首次应用顶层一次")
        self.assertNotIn(HASH_PREFIX, applied.text)
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(issued.json()["reauth_token"], applied.text)

        for path in ("/api/keys", "/api/keys/k-rotated-new", "/api/changes?limit=50"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self._assert_redacted(response.text, path)

        audit_text = json.dumps(self._audit_rows(), ensure_ascii=False)
        self.assertNotIn(PLAINTEXT_SENTINEL, audit_text)
        self.assertNotIn(HASH_PREFIX, audit_text)
        events_text = json.dumps(self._write_confirm_events(), ensure_ascii=False)
        self.assertNotIn(PLAINTEXT_SENTINEL, events_text)
        self.assertNotIn(HASH_PREFIX, events_text)
        # 密钥库只存哈希、不存明文。
        conn = sqlite3.connect(Path(main.KEYS_DB))
        try:
            hashes = [row[0] for row in conn.execute("SELECT key_hash FROM virtual_keys").fetchall()]
            new_hash = conn.execute(
                "SELECT key_hash FROM virtual_keys WHERE id = 'k-rotated-new'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertNotIn(PLAINTEXT_SENTINEL, "".join(hashes))
        self.assertEqual(len(new_hash), 64, "新密钥只存 64 位哈希")
        self.assertEqual(new_hash, hashlib.sha256((PLAINTEXT_SENTINEL + "k-rotated-new").encode()).hexdigest())


if __name__ == "__main__":
    unittest.main()
