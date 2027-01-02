"""议题 #270：临时封禁与解封密钥（管理面链路、权限范围、二次验证、审计与两线一致）。

对应 docs/test/270-临时封禁与解封密钥.md（AC-1 至 AC-4）。
只改测试与测试夹具，不改产品运行代码；所有密钥材料都是明显的测试哨兵。

覆盖：
- AC-1 页面封禁启用中密钥：预览确认影响面（目标前缀/主体/组织/近 N 天调用数或算不出来）、
  确认卡三项与不需重载、二次验证标记、取消零变化、应用后状态已封禁、审计一条 key 类含 blocked 改前改后且脱敏、
  对话 key_block 表单同链路同文案、列表/详情/对话状态同一文案；
- AC-2 解封已封禁密钥：确认预览按解封展示、取消零变化、应用后恢复启用中且记录/归属/历史不变、不重新给明文、
  审计 blocked true→false 无敏感；已封禁期间到期解封后显示已过期而不是启用中；对话 key_unblock 表单一致；
- AC-3 非法状态与重复封禁（已封禁再封禁、已吊销、已过期、归属链停用、不存在）预览拒绝并给逐字原因、
  不签发令牌、不写计划表、零变化不记变更审计；直接应用被拒零变化；旧库缺 blocked 列与缺新身份模型表/列
  失败关闭并提示 admin migrate --keys <path>、不自动迁移；
- AC-4 平台超管页面与对话、绑定范围管理员页面、无写权限与跨范围账号：无写权限入口不可见（前端断言）与直接提交 403
  零变化；绑定范围范围内成功、跨范围与不存在统一 403 同文案不泄露存在性；平台超管提交不存在预览拒；
  取消、缺失/错误/过期/重复使用二次验证零变化（reauth_failed 事件沿用，不产生变更审计）；权限矩阵不变；
  页面与对话动作语义、确认文案、状态与审计一致；返回与审计无敏感。

真实网关 admin_apply 的状态判定、拒绝文案逐字一致、旧库迁移提示、数据面失败关闭与上游零请求由
gateway/tests/key_block_270.rs 守卫；本文件用 GATEWAY_BIN 桩按网关子进程契约验证管理面链路。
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
from server.system import change_flow as change_flow

PASSWORD = "StrongPassw0rd!270"
WRONG_PASSWORD = "WrongPassw0rd!270"

# 明显测试哨兵：不是真实密钥，只用于证明响应与审计不回显密钥哈希或明文。
HASH_SENTINELS = (
    "HASH-FIXTURE-SENTINEL-270-ACTIVE",
    "HASH-FIXTURE-SENTINEL-270-CONTROL",
    "HASH-FIXTURE-SENTINEL-270-NOPREFIX",
    "HASH-FIXTURE-SENTINEL-270-BLOCKED",
    "HASH-FIXTURE-SENTINEL-270-BLKEXP",
    "HASH-FIXTURE-SENTINEL-270-EXPIRED",
    "HASH-FIXTURE-SENTINEL-270-REVOKED",
    "HASH-FIXTURE-SENTINEL-270-REVOKED-BLOCKED",
    "HASH-FIXTURE-SENTINEL-270-TEAM-A",
    "HASH-FIXTURE-SENTINEL-270-TEAM-B",
    "HASH-FIXTURE-SENTINEL-270-ORG-B",
    "HASH-FIXTURE-SENTINEL-270-USER-OFF",
    "HASH-FIXTURE-SENTINEL-270-USER-OFF-2",
)
PREFIX_ACTIVE = "agw-test270-active"
PREFIX_CONTROL = "agw-test270-control"
PREFIX_BLOCKED = "agw-test270-blocked"
PREFIX_BLOCKED_EXPIRED = "agw-test270-blkexp"
PREFIX_TEAM_A = "agw-test270-tma"

STUB_TEMPLATE = r'''#!/usr/bin/env python3
"""#270 测试桩：按网关 admin apply 子进程契约模拟 key.block / key.unblock 的预览/应用与审计。

状态判定与拒绝文案与网关（design/270）对齐：已吊销 > 已封禁 > 到期（无效/过期）> 归属链。
"""
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone

CONFIG_PATH = __CONFIG_PATH__
KEY_COLUMNS = (
    "key_prefix", "expires_at", "created_at", "note", "allowed_models", "blocked", "key_alias",
    "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
)
STATUS_TEXT = {
    "active": "启用中",
    "revoked": "已吊销",
    "blocked": "已封禁",
    "expired": "已过期",
    "expiry_invalid": "到期时间无效",
    "service_account_invalid": "服务账号归属异常",
    "key_owner_missing": "缺少归属",
    "team_missing": "团队缺失",
    "project_missing": "项目缺失",
    "project_team_mismatch": "项目与团队不一致",
    "agent_missing": "Agent 缺失",
    "organization_team_mismatch": "组织与团队不一致",
    "org_missing": "组织缺失",
    "organization_kind_invalid": "组织类型不受支持",
    "tenant_mismatch": "租户不一致",
    "user_missing": "用户缺失",
    "user_disabled": "用户已停用",
    "org_member_missing": "非组织成员",
    "org_member_disabled": "组织成员关系已停用",
    "team_member_missing": "非团队成员",
    "team_member_disabled": "团队成员关系已停用",
    "team_disabled": "团队已停用",
    "project_disabled": "项目已停用",
    "agent_disabled": "Agent 已停用或已隔离",
    "org_disabled": "组织已停用",
}
IDENTITY_TABLES = {
    "users": ("id", "tenant_id", "enabled", "status"),
    "organizations": ("id", "tenant_id", "kind", "enabled"),
    "organization_memberships": ("user_id", "organization_id", "enabled"),
    "teams": ("id", "tenant_id", "organization_id", "enabled"),
    "team_memberships": ("team_id", "user_id", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "enabled"),
    "agents": ("id", "tenant_id", "enabled", "kill_switch"),
}
BLOCKED_MISSING_ERROR = (
    "身份库的 virtual_keys 表没有 blocked 列，存不了密钥封禁状态（virtual_keys.blocked）。"
    "先运行 admin migrate --keys <path> 补齐"
)
IDENTITY_MISSING_ERROR = "身份库缺少新身份模型表或列，无法判定密钥状态，先运行 admin migrate --keys <path> 补齐"
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})$")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(text):
    if not isinstance(text, str) or not TS_RE.match(text):
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def insert_audit(conn, row):
    conn.execute(
        "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason,"
        " ops_json, result, category, scope, detail, changes_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        row,
    )


def key_columns(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()}


def row_view(conn, key_id):
    cols = key_columns(conn)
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


def load_maps(conn):
    for table, columns in IDENTITY_TABLES.items():
        present = {row[1] for row in conn.execute("PRAGMA table_info(" + table + ")").fetchall()}
        if not set(columns).issubset(present):
            return None
    users = {
        row["id"]: {"enabled": bool(row["enabled"]), "status": row["status"]}
        for row in conn.execute("SELECT id, enabled, status FROM users").fetchall()
    }
    teams = {
        row["id"]: {"organization_id": row["organization_id"], "enabled": bool(row["enabled"])}
        for row in conn.execute("SELECT id, organization_id, enabled FROM teams").fetchall()
    }
    projects = {
        row["id"]: {"team_id": row["team_id"], "enabled": bool(row["enabled"])}
        for row in conn.execute("SELECT id, team_id, enabled FROM projects").fetchall()
    }
    agents = {
        row["id"]: {"enabled": bool(row["enabled"]), "kill_switch": bool(row["kill_switch"])}
        for row in conn.execute("SELECT id, enabled, kill_switch FROM agents").fetchall()
    }
    organizations = {
        row["id"]: bool(row["enabled"])
        for row in conn.execute("SELECT id, enabled FROM organizations").fetchall()
    }
    org_memberships = {
        (row["user_id"], row["organization_id"]): bool(row["enabled"])
        for row in conn.execute("SELECT user_id, organization_id, enabled FROM organization_memberships").fetchall()
    }
    team_memberships = {
        (row["team_id"], row["user_id"]): bool(row["enabled"])
        for row in conn.execute("SELECT team_id, user_id, enabled FROM team_memberships").fetchall()
    }
    return {
        "users": users, "teams": teams, "projects": projects, "agents": agents,
        "organizations": organizations, "org_memberships": org_memberships,
        "team_memberships": team_memberships,
    }


def status_of(row, maps, now_unix):
    if not row["enabled"]:
        return "revoked"
    if row.get("blocked"):
        return "blocked"
    if row.get("expires_at") is not None:
        expires_unix = parse_ts(row["expires_at"])
        if expires_unix is None:
            return "expiry_invalid"
        if now_unix >= expires_unix:
            return "expired"
    user_id = row.get("user_id")
    team_id = row.get("team_id")
    project_id = row.get("project_id")
    agent_id = row.get("agent_id")
    org_id = row.get("organization_id")
    is_sa = bool(row.get("is_service_account"))
    if is_sa and (user_id or not team_id):
        return "service_account_invalid"
    if not user_id and not team_id and not agent_id:
        return "key_owner_missing"
    if user_id:
        user = maps["users"].get(user_id)
        if user is None:
            return "user_missing"
        if not user["enabled"] or user["status"] == "disabled":
            return "user_disabled"
    team = maps["teams"].get(team_id) if team_id else None
    if team_id:
        if team is None:
            return "team_missing"
        if not team["enabled"]:
            return "team_disabled"
    if project_id:
        project = maps["projects"].get(project_id)
        if project is None:
            return "project_missing"
        if not project["enabled"]:
            return "project_disabled"
        if not team_id or project["team_id"] != team_id:
            return "project_team_mismatch"
    if agent_id:
        agent = maps["agents"].get(agent_id)
        if agent is None:
            return "agent_missing"
        if not agent["enabled"] or agent["kill_switch"]:
            return "agent_disabled"
    team_org = team["organization_id"] if team else None
    if org_id and team_org and org_id != team_org:
        return "organization_team_mismatch"
    effective_org = org_id or team_org
    if not effective_org or effective_org not in maps["organizations"]:
        return "org_missing"
    if user_id:
        if (user_id, effective_org) not in maps["org_memberships"]:
            return "org_member_missing"
        if not maps["org_memberships"][(user_id, effective_org)]:
            return "org_member_disabled"
        if team_id:
            if (team_id, user_id) not in maps["team_memberships"]:
                return "team_member_missing"
            if not maps["team_memberships"][(team_id, user_id)]:
                return "team_member_disabled"
    if not maps["organizations"][effective_org]:
        return "org_disabled"
    return "active"


def block_error(status):
    if status == "active":
        return None
    if status == "blocked":
        return "密钥已封禁，无需重复封禁"
    if status == "revoked":
        return "密钥已吊销，不能封禁"
    if status == "expired":
        return "密钥已过期，不能封禁"
    if status == "expiry_invalid":
        return "密钥到期时间无效，不能封禁"
    return "密钥当前不是启用中（" + STATUS_TEXT.get(status, status) + "），不能封禁"


def unblock_error(status):
    if status == "blocked":
        return None
    if status == "revoked":
        return "密钥已吊销，不能解封"
    return "密钥未封禁，不能解封"


def build_plan(doc, keys_path):
    changes = []
    errors = []
    blocked_column = "blocked" in key_columns(sqlite3.connect(keys_path))
    conn = sqlite3.connect(keys_path)
    conn.row_factory = sqlite3.Row
    try:
        maps = load_maps(conn) if blocked_column else None
        now_unix = datetime.now(timezone.utc).timestamp()
        for op in doc.get("ops") or []:
            name = op.get("op") if isinstance(op, dict) else ""
            if name not in ("key.block", "key.unblock"):
                errors.append("测试桩不支持的操作：" + str(name))
                continue
            key_id = str(op.get("id") or "")
            before = row_view(conn, key_id)
            if not blocked_column:
                errors.append(BLOCKED_MISSING_ERROR)
                changes.append({"op": name, "id": key_id, "before": before, "after": None})
                continue
            if before is None:
                errors.append("密钥不存在：" + key_id)
                changes.append({"op": name, "id": key_id, "before": None, "after": None})
                continue
            after = dict(before)
            after["blocked"] = name == "key.block"
            if maps is None:
                errors.append(IDENTITY_MISSING_ERROR)
                changes.append({"op": name, "id": key_id, "before": before, "after": after})
                continue
            status = status_of(before, maps, now_unix)
            err = block_error(status) if name == "key.block" else unblock_error(status)
            if err:
                errors.append(err)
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
                    None, "；".join(report["errors"]), "[]",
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
                if before.get("blocked") != after.get("blocked"):
                    diff["blocked"] = [before.get("blocked"), after.get("blocked")]
                diffs.append({"op": change["op"], "id": change["id"], "diff": diff})
                kconn.execute(
                    "UPDATE virtual_keys SET blocked = ? WHERE id = ?",
                    (1 if after.get("blocked") else 0, change["id"]),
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


class KeyBlock270Tests(unittest.IsolatedAsyncioTestCase):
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
        self.root_id, _ = self._make_account("root270", "internal", "platform_admin")
        self.orgadmin_id, _ = self._make_account("orgadmin270", "external", None)
        self.teamlead_id, _ = self._make_account("teamlead270", "external", None)
        no_write = {}
        for login, role in (
            ("ops270", "ops"),
            ("cost270", "cost_admin"),
            ("readonly270", "internal_readonly"),
            ("member270", "internal_member"),
        ):
            account_id, _ = self._make_account(login, "internal", role)
            no_write[role] = account_id
        self.no_write_ids = no_write

        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        earlier_day = (now - timedelta(days=3)).date().isoformat()
        past = (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        created = (now - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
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
            INSERT INTO users VALUES ('sub-off', 't1', 'internal', 'carol', 'Carol', 'Carol', 0, 'disabled');
            INSERT INTO organization_memberships VALUES ('sub-1', 'org-a', 'org_member', 1);
            INSERT INTO organization_memberships VALUES ('sub-2', 'org-a', 'org_member', 1);
            INSERT INTO organization_memberships VALUES ('sub-2', 'org-b', 'org_member', 1);
            INSERT INTO organization_memberships VALUES ('sub-off', 'org-a', 'org_member', 1);
            INSERT INTO organization_memberships VALUES ('{self.orgadmin_id}', 'org-a', 'org_admin', 1);
            INSERT INTO organization_memberships VALUES ('{self.teamlead_id}', 'org-a', 'org_member', 1);
            INSERT INTO teams VALUES ('tm-a', 't1', 'org-a', '团队 A', 'team-a', '', NULL, 1);
            INSERT INTO teams VALUES ('tm-b', 't1', 'org-b', '团队 B', 'team-b', '', NULL, 1);
            INSERT INTO team_memberships VALUES ('tm-a', '{self.teamlead_id}', 'admin', 1);
            INSERT INTO team_memberships VALUES ('tm-b', 'sub-2', 'user', 1);
            INSERT INTO projects VALUES ('p-a', 't1', 'tm-a', 'proj-a', '项目 A', '', NULL, 1);
            INSERT INTO projects VALUES ('p-b', 't1', 'tm-b', 'proj-b', '项目 B', '', NULL, 1);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-active', 't1', '{HASH_SENTINELS[0]}', 1, NULL, '{PREFIX_ACTIVE}',
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-control', 't1', '{HASH_SENTINELS[1]}', 1, NULL, '{PREFIX_CONTROL}',
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-noprefix', 't1', '{HASH_SENTINELS[2]}', 1, NULL, NULL,
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-blocked', 't1', '{HASH_SENTINELS[3]}', 1, NULL, '{PREFIX_BLOCKED}',
                '{created}', '', NULL, 1, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-blocked-expired', 't1', '{HASH_SENTINELS[4]}', 1, '{past}', '{PREFIX_BLOCKED_EXPIRED}',
                '{created}', '', NULL, 1, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-blocked-off', 't1', 'HASH-FIXTURE-SENTINEL-270-USER-OFF', 1, NULL, 'agw-test270-blkoff',
                '{created}', '', NULL, 1, '', 'sub-off', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-user-disabled', 't1', '{HASH_SENTINELS[12]}', 1, NULL, 'agw-test270-useroff',
                '{created}', '', NULL, 0, '', 'sub-off', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-expired', 't1', '{HASH_SENTINELS[5]}', 1, '{past}', 'agw-test270-expired',
                '{created}', '', NULL, 0, '', 'sub-2', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-revoked', 't1', '{HASH_SENTINELS[6]}', 0, NULL, 'agw-test270-revoked',
                '{created}', '', NULL, 0, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-revoked-blocked', 't1', '{HASH_SENTINELS[7]}', 0, '{past}', 'agw-test270-revexp',
                '{created}', '', NULL, 1, '', 'sub-1', 'org-a', NULL, NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-team-a', 't1', '{HASH_SENTINELS[8]}', 1, NULL, '{PREFIX_TEAM_A}',
                '{created}', '', NULL, 0, '', NULL, 'org-a', 'tm-a', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-team-b', 't1', '{HASH_SENTINELS[9]}', 1, NULL, 'agw-test270-tmb',
                '{created}', '', NULL, 0, '', NULL, 'org-b', 'tm-b', NULL, NULL, 0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
                created_at, note, allowed_models, blocked, key_alias, user_id, organization_id,
                team_id, project_id, agent_id, is_service_account)
                VALUES ('k-org-b', 't1', '{HASH_SENTINELS[10]}', 1, NULL, 'agw-test270-orgb',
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
                    earlier_day, "org-a", "internal", "", "", "k-active", "m-alpha", "deepseek",
                    "e1", 200, 2, 0, 0, 20, 10, 0, 0, f"{earlier_day}T08:00:00Z",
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

        self.session_ctx = self._ctx(self.root_id, "root270", "internal")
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
            mock.patch.object(change_flow, "_plans", self.plans),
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
            "session_id": "sess-270-" + login,
        }

    def _as_root(self) -> None:
        self.session_ctx = self._ctx(self.root_id, "root270", "internal")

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

    def _table_names(self) -> list[str]:
        conn = sqlite3.connect(self.keys)
        try:
            return sorted(
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            )
        finally:
            conn.close()

    def _key_columns(self) -> list[str]:
        conn = sqlite3.connect(self.keys)
        try:
            return [row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()]
        finally:
            conn.close()

    def _keys_snapshot(self) -> list[tuple]:
        conn = sqlite3.connect(self.keys)
        try:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()]
            return conn.execute(
                "SELECT " + ", ".join(cols) + " FROM virtual_keys ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def _key_row(self, key_id: str) -> dict:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()]
            row = conn.execute(
                "SELECT " + ", ".join(cols) + " FROM virtual_keys WHERE id = ?", (key_id,)
            ).fetchone()
            return dict(row) if row is not None else None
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

    async def _plan(
        self,
        op: str,
        key_id: str,
        *,
        form: dict | None = None,
        reason: str = "封禁测试",
    ) -> httpx.Response:
        body: dict = {"ops": [{"op": op, "id": key_id}], "reason": reason}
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

    def _assert_zero_change(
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

    # ── AC-1：封禁启用中密钥 ─────────────────────────────────────────────────

    async def test_ac1_block_active_key_plan_apply_audit_status_and_chat_consistency(self) -> None:
        keys_before = self._keys_snapshot()
        self.assertEqual(self._audit_rows(), [])

        planned = await self._plan("key.block", "k-active", reason="临时封禁排查")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "计划响应")
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertIs(body["report"]["reload_required"], False)
        change = body["report"]["changes"][0]
        self.assertEqual(change["op"], "key.block")
        self.assertEqual(change["id"], "k-active")
        self.assertIs(change["before"]["blocked"], False)
        self.assertIs(change["after"]["blocked"], True)
        self.assertEqual(change["after"], {**change["before"], "blocked": True})

        impact = body["impact"]
        self.assertTrue(impact["available"])
        self.assertEqual(impact["window_days"], 30)
        self.assertEqual(
            impact["key_ops"],
            [
                {
                    "op": "key.block",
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
        self.assertIn("key.block", confirm["what"])
        self.assertIn("k-active", confirm["what"])
        self.assertIn("不涉及（这份变更动的是身份库", confirm["model_groups"])
        self.assertEqual(confirm["reload"], "不需要重载")

        self.assertIs(body["reauth"]["required"], True)
        self.assertEqual(body["reauth"]["ops"], ["key.block"])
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
        self.assertEqual(doc["ops"], [{"op": "key.block", "id": "k-active"}])
        self.assertEqual(doc["reason"], "临时封禁排查")
        self.assertNotIn("affected_orgs", doc)

        # 预览与取消零变化；状态仍为启用中
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="取消/预览"
        )
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-active"]["status"], "active")

        # 正确二次验证后应用：状态已封禁、记录保留、不重载、审计一条
        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self._assert_redacted(applied.text, "应用响应")
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["reload"], {"called": False, "ok": None, "detail": None})
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertNotIn("secret", result)
        self.assertNotIn("secret", result["report"])

        apply_calls = self._apply_calls()
        self.assertEqual(len(apply_calls), 1)
        self.assertFalse(apply_calls[0]["plan"])
        self.assertEqual(apply_calls[0]["doc"]["actor"], self.root_id)
        self.assertEqual(apply_calls[0]["doc"]["reason"], "临时封禁排查")
        self.assertEqual(apply_calls[0]["doc"]["affected_orgs"], ["org-a"])

        after_block = self._key_row("k-active")
        self.assertEqual(after_block["id"], "k-active")
        self.assertEqual(after_block["enabled"], 1)
        self.assertEqual(after_block["blocked"], 1, "封禁只把 blocked 置 1")
        self.assertEqual(after_block["key_hash"], HASH_SENTINELS[0], "密钥行与哈希保留")
        self.assertEqual(
            (after_block["user_id"], after_block["organization_id"], after_block["key_prefix"]),
            ("sub-1", "org-a", PREFIX_ACTIVE),
            "主体/组织/前缀保留",
        )
        self.assertEqual(self._key_row("k-control")["blocked"], 0, "对照密钥不变")

        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self._assert_redacted(self._audit_text(), "审计记录")
        entry = audit[0]
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["category"], "key")
        self.assertEqual(entry["scope"], "org-a")
        self.assertEqual(entry["reason"], "临时封禁排查")
        self.assertEqual(json.loads(entry["ops_json"]), [{"op": "key.block", "id": "k-active"}])
        self.assertEqual(
            json.loads(entry["changes_json"]),
            [{"op": "key.block", "id": "k-active", "diff": {"blocked": [False, True]}}],
        )

        changes = await self.client.get("/api/changes", params={"category": "key"})
        self.assertEqual(changes.status_code, 200, changes.text)
        self._assert_redacted(changes.text, "变更记录接口")
        records = [row for row in changes.json()["changes"] if row["change_id"] == entry["change_id"]]
        self.assertEqual(len(records), 1, "审计可查且可按分类检索")
        self.assertEqual(records[0]["changes"][0]["diff"], {"blocked": [False, True]})

        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        self._assert_redacted(listed.text, "密钥列表")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-active"]["status"], "blocked")
        self.assertIs(rows["k-active"]["blocked"], True)
        self.assertEqual(rows["k-active"]["key_prefix"], PREFIX_ACTIVE)
        self.assertEqual(rows["k-control"]["status"], "active", "对照密钥正常")
        self.assertIs(rows["k-control"]["blocked"], False)

        detail = await self.client.get("/api/keys/k-active")
        self.assertEqual(detail.status_code, 200, detail.text)
        self._assert_redacted(detail.text, "密钥详情")
        self.assertEqual(detail.json()["key"]["status"], "blocked")
        self.assertEqual(detail.json()["key"]["status"], rows["k-active"]["status"], "列表与详情状态一致")

        # 对话 list_keys 与页面同一状态文案
        chat_list = chat_tools.tool_list_keys({}, self.session_ctx)
        self.assertTrue(chat_list.get("ok"), chat_list)
        chat_rows = {row["id"]: row for row in chat_list["keys"]}
        self.assertEqual(chat_rows["k-active"]["status"], "blocked")
        self.assertEqual(chat_rows["k-active"]["status_text"], "已封禁")
        self.assertEqual(chat_rows["k-control"]["status"], "active")
        self.assertEqual(chat_rows["k-control"]["status_text"], "启用中")

        # 对话 key_block 表单预填与同文案
        proposed = chat_write.propose("key_block", {"id": "k-control"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "key.block")
        self.assertEqual(proposed["prefill"]["id"], "k-control")
        self.assertEqual(proposed["prefill"]["key_prefix"], PREFIX_CONTROL)
        self.assertIs(proposed["prefill"]["blocked"], False)
        self.assertIs(proposed["prefill"]["enabled"], True)
        self.assertIn("封禁", proposed["form"]["title"])
        self._assert_redacted(json.dumps(proposed, ensure_ascii=False), "对话表单预填")

    # ── AC-2：解封已封禁密钥 ─────────────────────────────────────────────────

    async def test_ac2_unblock_blocked_key_plan_apply_audit_and_status(self) -> None:
        keys_before = self._keys_snapshot()
        planned = await self._plan("key.unblock", "k-blocked", reason="排查结束解封")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "解封计划响应")
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertIs(body["report"]["reload_required"], False)
        change = body["report"]["changes"][0]
        self.assertEqual(change["op"], "key.unblock")
        self.assertIs(change["before"]["blocked"], True)
        self.assertIs(change["after"]["blocked"], False)
        self.assertEqual(change["after"], {**change["before"], "blocked": False})
        impact = body["impact"]
        self.assertEqual(
            impact["key_ops"],
            [
                {
                    "op": "key.unblock",
                    "id": "k-blocked",
                    "subject_id": "sub-1",
                    "enabled_before": True,
                    "key_prefix": PREFIX_BLOCKED,
                }
            ],
        )
        self.assertEqual(impact["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(impact["calls"], 0, "用量库可用且无调用为真实 0")
        confirm = body["confirm"]
        self.assertTrue(confirm["confirmable"], confirm)
        self.assertIn("key.unblock", confirm["what"])
        self.assertEqual(confirm["reload"], "不需要重载")
        self.assertEqual(body["reauth"]["ops"], ["key.unblock"])
        token = body["change_token"]
        self.assertTrue(token)

        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="解封取消"
        )
        self.assertEqual(self._key_row("k-blocked")["blocked"], 1)

        # 对话 key_unblock 表单预填封禁中状态
        proposed = chat_write.propose("key_unblock", {"id": "k-blocked"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "key.unblock")
        self.assertEqual(proposed["prefill"]["id"], "k-blocked")
        self.assertEqual(proposed["prefill"]["key_prefix"], PREFIX_BLOCKED)
        self.assertIs(proposed["prefill"]["blocked"], True, "解封前预填封禁中")
        self.assertIn("解封", proposed["form"]["title"])
        self._assert_redacted(json.dumps(proposed, ensure_ascii=False), "对话解封表单预填")

        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self._assert_redacted(applied.text, "解封应用响应")
        result = applied.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["reload"], {"called": False, "ok": None, "detail": None})
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertNotIn("secret", result)
        self.assertNotIn("secret", result["report"])

        # 记录、归属、历史不变，不重新显示明文
        after_row = self._key_row("k-blocked")
        self.assertEqual(after_row["blocked"], 0)
        self.assertEqual(after_row["enabled"], 1)
        self.assertEqual(after_row["key_hash"], HASH_SENTINELS[3], "哈希不变")
        self.assertEqual(
            (after_row["user_id"], after_row["organization_id"], after_row["key_prefix"]),
            ("sub-1", "org-a", PREFIX_BLOCKED),
            "归属与展示不变",
        )
        before_columns = self._key_columns()
        before_row = dict(zip(before_columns, [row for row in keys_before if row[0] == "k-blocked"][0]))
        for column, value in before_row.items():
            if column == "blocked":
                continue
            self.assertEqual(after_row[column], value, f"解封不得改动 {column}")
        self.assertEqual(self._key_row("k-control")["blocked"], 0)

        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self._assert_redacted(self._audit_text(), "解封审计")
        entry = audit[0]
        self.assertEqual(entry["category"], "key")
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(
            json.loads(entry["changes_json"]),
            [{"op": "key.unblock", "id": "k-blocked", "diff": {"blocked": [True, False]}}],
        )

        detail = await self.client.get("/api/keys/k-blocked")
        self.assertEqual(detail.status_code, 200, detail.text)
        self._assert_redacted(detail.text, "解封后详情")
        self.assertEqual(detail.json()["key"]["status"], "active")
        self.assertIs(detail.json()["key"]["blocked"], False)
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-blocked"]["status"], "active")

        # 解封后对话预填反映当前状态（未封禁）
        proposed_after = chat_write.propose("key_unblock", {"id": "k-blocked"})
        self.assertTrue(proposed_after["ok"], proposed_after)
        self.assertIs(proposed_after["prefill"]["blocked"], False)

    async def test_ac2_unblock_blocked_expired_shows_expired_after_apply(self) -> None:
        before = self._key_row("k-blocked-expired")
        planned = await self._plan("key.unblock", "k-blocked-expired", reason="到期解封")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"])
        self.assertTrue(body["confirm"]["confirmable"], body["confirm"])
        token = body["change_token"]
        self.assertTrue(token)
        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertNotIn("secret", applied.json())

        after = self._key_row("k-blocked-expired")
        self.assertEqual(after["blocked"], 0)
        self.assertEqual(after["enabled"], 1, "解封不把密钥改成吊销")
        self.assertEqual(after["expires_at"], before["expires_at"], "到期时间不变")

        detail = await self.client.get("/api/keys/k-blocked-expired")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(
            detail.json()["key"]["status"], "expired",
            "已封禁期间到期的密钥解封后显示已过期，不恢复为启用中",
        )
        self.assertIs(detail.json()["key"]["blocked"], False)
        listed = await self.client.get("/api/keys")
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-blocked-expired"]["status"], "expired")
        chat_list = chat_tools.tool_list_keys({}, self.session_ctx)
        chat_rows = {row["id"]: row for row in chat_list["keys"]}
        self.assertEqual(chat_rows["k-blocked-expired"]["status"], "expired")
        self.assertEqual(chat_rows["k-blocked-expired"]["status_text"], "已过期")

        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertEqual(
            json.loads(audit[0]["changes_json"]),
            [{"op": "key.unblock", "id": "k-blocked-expired", "diff": {"blocked": [True, False]}}],
        )

    # ── AC-3：非法状态与重复封禁预览拒绝、零变化、不签发令牌 ────────────────

    async def test_ac3_invalid_states_rejected_in_preview_without_token_or_change(self) -> None:
        keys_before = self._keys_snapshot()
        cases = [
            ("key.block", "k-blocked", "密钥已封禁，无需重复封禁"),
            ("key.block", "k-blocked-expired", "密钥已封禁，无需重复封禁"),
            ("key.block", "k-blocked-off", "密钥已封禁，无需重复封禁"),
            ("key.unblock", "k-active", "密钥未封禁，不能解封"),
            ("key.block", "k-revoked", "密钥已吊销，不能封禁"),
            ("key.unblock", "k-revoked", "密钥已吊销，不能解封"),
            ("key.block", "k-revoked-blocked", "密钥已吊销，不能封禁"),
            ("key.unblock", "k-revoked-blocked", "密钥已吊销，不能解封"),
            ("key.block", "k-expired", "密钥已过期，不能封禁"),
            ("key.unblock", "k-expired", "密钥未封禁，不能解封"),
            ("key.block", "k-user-disabled", "密钥当前不是启用中（用户已停用），不能封禁"),
            ("key.unblock", "k-user-disabled", "密钥未封禁，不能解封"),
            ("key.block", "k-missing", "密钥不存在：k-missing"),
            ("key.unblock", "k-missing", "密钥不存在：k-missing"),
        ]
        for index, (op, key_id, message) in enumerate(cases):
            with self.subTest(op=op, key_id=key_id):
                planned = await self._plan(op, key_id, reason=f"拒绝场景 {index}")
                self.assertEqual(planned.status_code, 200, planned.text)
                self._assert_redacted(planned.text, "被拒计划响应")
                body = planned.json()
                self.assertFalse(body["report"]["ok"], body["report"])
                self.assertEqual(body["report"]["errors"], [message], "拒绝文案逐字一致")
                self.assertEqual(body["report"]["exit_code"], 2)
                self.assertIs(body["report"]["reload_required"], False)
                self.assertIsNone(body["change_token"], "被拒计划不得签发 change_token")
                self.assertEqual(self.plans, {}, "被拒计划不得写入计划表")
                confirm = body["confirm"]
                self.assertFalse(confirm["confirmable"])
                self.assertIn(message, confirm["missing"])

        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="非法状态预览"
        )
        self.assertEqual(len(self._plan_calls()), len(cases))
        self.assertEqual(len(self._audit_rows()), 0, "拒绝不产生变更审计")

        forged = await self._apply("forged-token-270")
        self.assertEqual(forged.status_code, 422)
        self.assertEqual(forged.json()["error"], "change_token_invalid")
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="伪造令牌"
        )

    async def test_ac3_old_store_missing_blocked_column_or_identity_model_fails_closed(self) -> None:
        # 1) 缺 blocked 列：读侧可读，写侧失败关闭并提示迁移，零变化、不自动迁移
        conn = sqlite3.connect(self.keys)
        conn.execute("ALTER TABLE virtual_keys DROP COLUMN blocked")
        conn.commit()
        conn.close()
        cols_after_drop = self._key_columns()
        snapshot = self._keys_snapshot()

        planned = await self._plan("key.block", "k-active", reason="旧库缺封禁列")
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertFalse(body["report"]["ok"], body["report"])
        error_text = "；".join(body["report"]["errors"])
        self.assertIn("virtual_keys.blocked", error_text)
        self.assertIn("admin migrate --keys <path>", error_text)
        self.assertIn("补齐", error_text)
        self.assertIsNone(body["change_token"])
        self.assertFalse(body["confirm"]["confirmable"])
        self.assertIn("admin migrate --keys <path>", " ".join(body["confirm"]["missing"]))
        self.assertEqual(self.plans, {})
        self._assert_zero_change(
            keys_before=snapshot, audit_before=0, apply_calls_before=0, label="缺 blocked 列预览"
        )
        self.assertEqual(self._key_columns(), cols_after_drop, "不得自动迁移补列")

        prefill = chat_write.propose("key_block", {"id": "k-active"})
        self.assertFalse(prefill["ok"])
        self.assertIn("admin migrate --keys", prefill["error"])

        # 2) 缺新身份模型表/列：无法判定状态，同样失败关闭并提示迁移，零变化、不自动迁移
        conn = sqlite3.connect(self.keys)
        conn.execute("DROP TABLE users")
        conn.commit()
        conn.close()
        tables_after_drop = self._table_names()
        snapshot2 = self._keys_snapshot()
        planned2 = await self._plan("key.block", "k-active", reason="旧库缺身份模型")
        self.assertEqual(planned2.status_code, 200, planned2.text)
        body2 = planned2.json()
        self.assertFalse(body2["report"]["ok"], body2["report"])
        error_text2 = "；".join(body2["report"]["errors"])
        self.assertIn("admin migrate --keys <path>", error_text2)
        self.assertIsNone(body2["change_token"])
        self._assert_zero_change(
            keys_before=snapshot2, audit_before=0, apply_calls_before=0, label="缺身份模型预览"
        )
        tables_now = self._table_names()
        self.assertEqual(tables_now, tables_after_drop, "不得自动建表/迁移")

    # ── AC-4：权限、绑定范围、二次验证、两线一致与权限矩阵 ───────────────────

    async def test_ac4_scope_permissions_and_no_write_roles_fail_closed(self) -> None:
        keys_before = self._keys_snapshot()

        # 平台超管提交不存在：预览被拒并给「密钥不存在」，不签发令牌零变化
        missing = await self._plan("key.block", "k-missing", reason="平台超管不存在目标")
        self.assertEqual(missing.status_code, 200, missing.text)
        body = missing.json()
        self.assertFalse(body["report"]["ok"])
        self.assertEqual(body["report"]["errors"], ["密钥不存在：k-missing"])
        self.assertIsNone(body["change_token"])
        self.assertFalse(body["confirm"]["confirmable"])
        self.assertEqual(self.plans, {})
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="平台超管不存在目标"
        )

        # 组织管理员：本范围成功，跨范围与不存在统一 403 同文案不泄露存在性
        self._as(self.orgadmin_id, "orgadmin270", "external")
        allowed = await self._plan("key.block", "k-active", reason="组织管理员本范围封禁")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        token = allowed.json()["change_token"]
        self.assertTrue(token, allowed.json()["report"])
        applied = await self._apply_with_password(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(self._key_row("k-active")["blocked"], 1)
        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["actor"], self.orgadmin_id)

        keys_after = self._keys_snapshot()
        cross = await self._plan("key.block", "k-org-b", reason="组织管理员跨组织")
        absent = await self._plan("key.block", "k-missing", reason="组织管理员不存在目标")
        for response, label in ((cross, "跨范围"), (absent, "不存在")):
            self.assertEqual(response.status_code, 403, f"{label}: {response.text}")
            denied = response.json()
            self.assertEqual(denied["error"], "forbidden")
            self.assertEqual(denied["reason"], "out_of_scope")
            self.assertEqual(denied["message"], "只能操作所属组织或本团队的密钥。")
            self.assertNotIn("k-org-b", response.text, "不得回显目标编号")
            self.assertNotIn("k-missing", response.text, "不得回显目标编号")
        self.assertEqual(cross.json()["message"], absent.json()["message"], "跨范围与不存在同文案")
        self._assert_zero_change(
            keys_before=keys_after, audit_before=1, apply_calls_before=1, label="组织管理员跨范围"
        )

        # 组织管理员无对话入口（既有矩阵 chat.use 禁止）
        denied_tool = chat_routes.run_tool(
            "propose_key_block", {"id": "k-active"}, role="org_admin"
        )
        self.assertFalse(denied_tool["ok"], denied_tool)
        self.assertIn("权限", denied_tool["error"])

        # 团队管理员：本团队成功，跨团队与同组织个人密钥 403 同文案
        self._as(self.teamlead_id, "teamlead270", "external")
        team_allowed = await self._plan("key.block", "k-team-a", reason="团队管理员本团队")
        self.assertEqual(team_allowed.status_code, 200, team_allowed.text)
        team_token = team_allowed.json()["change_token"]
        self.assertTrue(team_token)
        team_applied = await self._apply_with_password(team_token)
        self.assertEqual(team_applied.status_code, 200, team_applied.text)
        self.assertEqual(self._key_row("k-team-a")["blocked"], 1)
        self.assertEqual(len(self._audit_rows()), 2)

        keys_after_team = self._keys_snapshot()
        for key_id, label in (("k-team-b", "跨团队"), ("k-active", "同组织非本团队"), ("k-missing", "不存在")):
            with self.subTest(key_id=key_id):
                denied = await self._plan("key.block", key_id, reason=label)
                self.assertEqual(denied.status_code, 403, denied.text)
                body = denied.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["reason"], "out_of_scope")
                self.assertEqual(body["message"], "只能操作所属组织或本团队的密钥。")
                self.assertNotIn(key_id, denied.text)
        self._assert_zero_change(
            keys_before=keys_after_team, audit_before=2, apply_calls_before=2, label="团队管理员跨范围"
        )

        # 无密钥写权限角色：直接提交 403 零变化，对话写表单同样拒绝
        for role, account_id in self.no_write_ids.items():
            with self.subTest(role=role):
                self._as(account_id, account_id, "internal")
                denied = await self._plan("key.block", "k-control", reason=f"{role} 直接提交")
                self.assertEqual(denied.status_code, 403, denied.text)
                body = denied.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "key.write")
                denied_tool = chat_routes.run_tool(
                    "propose_key_block", {"id": "k-control"}, role=role
                )
                self.assertFalse(denied_tool["ok"], denied_tool)
                self.assertIn("权限", denied_tool["error"])
        self._assert_zero_change(
            keys_before=keys_after_team, audit_before=2, apply_calls_before=2, label="无写权限角色"
        )

        # 有权限账号预览后，无权限账号拿同一令牌直接应用也被拒且零变化
        self._as_root()
        planned = await self._plan("key.block", "k-control", reason="跨账号令牌测试")
        token = planned.json()["change_token"]
        self.assertTrue(token)
        self._as(self.no_write_ids["internal_readonly"], "readonly270", "internal")
        denied_apply = await self._apply(token)
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(denied_apply.json()["error"], "forbidden")
        self.assertEqual(denied_apply.json()["action"], "key.write")
        self._assert_zero_change(
            keys_before=keys_after_team, audit_before=2, apply_calls_before=2, label="无权限直接应用"
        )

    async def test_ac4_reauth_cancel_missing_wrong_expired_reused_zero_change(self) -> None:
        keys_before = self._keys_snapshot()
        planned = await self._plan("key.block", "k-active", reason="二次验证与取消")
        self.assertEqual(planned.status_code, 200, planned.text)
        token = planned.json()["change_token"]
        self.assertTrue(token)
        self.assertEqual(planned.json()["reauth"]["ops"], ["key.block"])

        # 取消：不调用应用，零变化
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="取消"
        )

        # 缺二次验证凭据
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["ops"], ["key.block"])
        self.assertIn(token, self.plans, "未通过二次验证的计划不得被消耗")
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="缺二次验证"
        )

        # 错误二次验证凭据
        invalid = await self._apply(token, proof="bad-reauth-token-270")
        self.assertEqual(invalid.status_code, 403, invalid.text)
        self.assertEqual(invalid.json()["error"], "reauth_invalid")
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="错二次验证凭据"
        )

        # 错误当前密码：401，既有 reauth_failed 事件按现状记录，不属于变更审计，零变化
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self._assert_redacted(wrong.text, "错误二次验证响应")
        failed_events = self.store.list_auth_events(limit=20, event="reauth_failed")
        self.assertEqual(len(failed_events), 1, "错误密码按现状记一条 reauth_failed 认证事件")
        self.assertEqual(failed_events[0]["result"], "failed")
        self.assertEqual(self._audit_rows(), [], "认证事件不是变更审计")
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="错误当前密码"
        )

        # 过期二次验证凭证：403 reauth_expired，零变化，计划不被消耗
        reauthed = await self._reauth(token)
        self.assertEqual(reauthed.status_code, 200, reauthed.text)
        proof = reauthed.json()["reauth_token"]
        conn = sqlite3.connect(self.admin)
        conn.execute("UPDATE admin_reauth_tokens SET expires_at=1")
        conn.commit()
        conn.close()
        expired = await self._apply(token, proof=proof)
        self.assertEqual(expired.status_code, 403, expired.text)
        self.assertEqual(expired.json()["error"], "reauth_expired")
        self.assertIn(token, self.plans)
        self._assert_zero_change(
            keys_before=keys_before, audit_before=0, apply_calls_before=0, label="过期二次验证"
        )

        # 正确二次验证：一次成功，记一条变更审计，不重载
        reauthed2 = await self._reauth(token)
        self.assertEqual(reauthed2.status_code, 200, reauthed2.text)
        self._assert_redacted(reauthed2.text, "二次验证响应")
        proof2 = reauthed2.json()["reauth_token"]
        self.assertTrue(proof2)
        applied = await self._apply(token, proof=proof2)
        self.assertEqual(applied.status_code, 200, applied.text)
        self._assert_redacted(applied.text, "应用响应")
        self.assertNotIn(proof2, applied.text, "响应不得回显二次验证凭证")
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertEqual(applied.json()["reload"]["called"], False)
        self.assertEqual(self._key_row("k-active")["blocked"], 1)
        audit = self._audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["result"], "applied")
        self.assertEqual(audit[0]["category"], "key")
        self._assert_redacted(self._audit_text(), "成功封禁审计")

        # 重复使用二次验证：新计划携带已核销/不属于本计划的凭证被拒且零变化
        second = await self._plan("key.block", "k-control", reason="重复使用二次验证")
        self.assertEqual(second.status_code, 200, second.text)
        token2 = second.json()["change_token"]
        self.assertTrue(token2)
        scope_reused = await self._apply(token2, proof=proof2)
        self.assertEqual(scope_reused.status_code, 403, scope_reused.text)
        self.assertIn(
            scope_reused.json()["error"], ("reauth_scope_mismatch", "reauth_consumed")
        )
        self.assertEqual(self._key_row("k-control")["blocked"], 0)
        self.assertEqual(len(self._audit_rows()), 1)

        # 同一计划二次验证凭证核销后再用：reauth_consumed
        fresh = await self._reauth(token2)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        proof3 = fresh.json()["reauth_token"]
        context = change_flow._change_context(token2)
        ok, reason = self.store.consume_reauth_token(
            proof3, self.root_id, "sess-270-root270", main.REAUTH_SCOPE, context
        )
        self.assertTrue(ok, reason)
        reused = await self._apply(token2, proof=proof3)
        self.assertEqual(reused.status_code, 403, reused.text)
        self.assertEqual(reused.json()["error"], "reauth_consumed")
        self.assertIn(token2, self.plans)
        self.assertEqual(self._key_row("k-control")["blocked"], 0)
        self.assertEqual(len(self._audit_rows()), 1)

        # 重新取一份正确二次验证凭证完成第二把封禁
        applied2 = await self._apply_with_password(token2)
        self.assertEqual(applied2.status_code, 200, applied2.text)
        self.assertEqual(applied2.json()["exit_code"], 0)
        self.assertEqual(self._key_row("k-control")["blocked"], 1)
        self.assertEqual(len(self._audit_rows()), 2)
        self.assertIs(applied2.json()["report"]["reload_required"], False)
        self.gateway_reload.assert_not_awaited()

    async def test_ac4_two_line_same_plan_confirm_state_audit_and_matrix_unchanged(self) -> None:
        # 权限矩阵与敏感操作清单不变
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_block"], "key.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_unblock"], "key.write")
        self.assertEqual(perm.action_for_op("key.block"), "key.write")
        self.assertEqual(perm.action_for_op("key.unblock"), "key.write")
        for op in ("key.block", "key.unblock"):
            self.assertEqual(main._sensitive_ops([{"op": op, "id": "k1"}]), [op])
        self.assertFalse(perm.evaluate("org_admin", "chat.use", bound=True).allowed)
        self.assertFalse(perm.evaluate("ops", "key.write").allowed)
        self.assertTrue(perm.evaluate("platform_admin", "key.write").allowed)
        self.assertTrue(perm.evaluate("org_admin", "key.write", bound=True).allowed)

        # 对话 key_block 表单与页面同链路同文案
        proposed = chat_write.propose("key_block", {"id": "k-active"})
        self.assertTrue(proposed["ok"], proposed)
        form = proposed["form"]
        self.assertEqual(form["action"], "plan_key_block")
        fields = {field["name"]: field for field in form["fields"]}
        self.assertTrue(fields["id"].get("required"))
        self.assertEqual(fields["id"]["value"], "k-active")
        self.assertEqual(fields["key_prefix"]["value"], PREFIX_ACTIVE)
        self.assertEqual(fields["blocked"]["value"], "false")
        self.assertEqual(fields["enabled"]["value"], "true")
        via_tool = chat_routes.run_tool(
            "propose_key_block", {"id": "k-active"}, role="platform_admin"
        )
        self.assertTrue(via_tool["ok"], via_tool)
        self._assert_redacted(json.dumps(via_tool, ensure_ascii=False), "对话工具结果")

        page_plan = await self._plan("key.block", "k-active", reason="页面封禁")
        self.assertEqual(page_plan.status_code, 200, page_plan.text)
        chat_plan = await self._plan(
            "key.block",
            "k-active",
            form={"kind": "key_block", "values": {"id": "k-active", "key_prefix": PREFIX_ACTIVE}},
            reason="对话封禁",
        )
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

        applied = await self._apply_with_password(chat_body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertNotIn("secret", applied.json())
        detail = await self.client.get("/api/keys/k-active")
        self.assertEqual(detail.json()["key"]["status"], "blocked")
        self.assertEqual(len(self._audit_rows()), 1)
        self.assertEqual(
            json.loads(self._audit_rows()[0]["changes_json"]),
            [{"op": "key.block", "id": "k-active", "diff": {"blocked": [False, True]}}],
        )

        # 对话 key_unblock 表单与页面解封同源
        proposed_unblock = chat_write.propose("key_unblock", {"id": "k-blocked"})
        self.assertTrue(proposed_unblock["ok"], proposed_unblock)
        form_unblock = proposed_unblock["form"]
        self.assertEqual(form_unblock["action"], "plan_key_unblock")
        fields_unblock = {field["name"]: field for field in form_unblock["fields"]}
        self.assertEqual(fields_unblock["id"]["value"], "k-blocked")
        self.assertEqual(fields_unblock["key_prefix"]["value"], PREFIX_BLOCKED)
        self.assertEqual(fields_unblock["blocked"]["value"], "true")
        via_unblock = chat_routes.run_tool(
            "propose_key_unblock", {"id": "k-blocked"}, role="platform_admin"
        )
        self.assertTrue(via_unblock["ok"], via_unblock)

        page_unblock = await self._plan("key.unblock", "k-blocked", reason="页面解封")
        self.assertEqual(page_unblock.status_code, 200, page_unblock.text)
        chat_unblock = await self._plan(
            "key.unblock",
            "k-blocked",
            form={"kind": "key_unblock", "values": {"id": "k-blocked", "key_prefix": PREFIX_BLOCKED}},
            reason="对话解封",
        )
        self.assertEqual(chat_unblock.status_code, 200, chat_unblock.text)
        self.assertEqual(page_unblock.json()["impact"], chat_unblock.json()["impact"])
        self.assertEqual(page_unblock.json()["confirm"], chat_unblock.json()["confirm"])
        self.assertEqual(page_unblock.json()["reauth"], chat_unblock.json()["reauth"])

        applied_unblock = await self._apply_with_password(chat_unblock.json()["change_token"])
        self.assertEqual(applied_unblock.status_code, 200, applied_unblock.text)
        self.assertEqual(applied_unblock.json()["exit_code"], 0)
        self.assertEqual(applied_unblock.json()["reload"]["called"], False)
        self.assertEqual(self._key_row("k-blocked")["blocked"], 0)
        self.assertEqual(
            self._audit_rows()[-1]["result"], "applied",
        )
        self.assertEqual(
            json.loads(self._audit_rows()[-1]["changes_json"]),
            [{"op": "key.unblock", "id": "k-blocked", "diff": {"blocked": [True, False]}}],
        )
        self._assert_redacted(self._audit_text(), "两线审计")


if __name__ == "__main__":
    unittest.main()
