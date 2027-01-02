"""议题 #141：维护团队成员与成员密钥级联（管理面链路、审计范围与角色边界）。

对应 docs/test/141-维护团队成员与成员密钥级联.md（AC-1 至 AC-4）。只改测试与夹具，不改产品运行代码；
密钥哈希/前缀均为明显测试哨兵（SENTINEL-*），不写任何真实口令或令牌。

- 管理面 `/api/change/plan` → 预览确认 → `/api/change/apply` 链路用 GATEWAY_BIN 测试桩按网关
  `admin apply` 子进程契约模拟 `team.member.*` / `team.*` / `org.member.*`，以及停用用户新加入拒绝、
  最后启用团队管理员保护（用户停用或成员关系停用的管理员不计入）与本团队非服务账号密钥级联。
  真实网关的校验、落库、数据面立即失败关闭与旧身份库退出码 2 口径由 Rust 用例守卫：
  `gateway/src/admin_apply/tests/team_member_tests.rs` 与 `gateway/tests/team_member_lifecycle.rs`。
- AC-1/AC-2：页面与对话同操作、取消零变化、重复添加按修改不新增行、停用用户仅新加入拒绝且存量行
  改角色/启停/移除放行、最后管理员三类操作拒绝与双管理员放行、应用时并发复查记 rejected 审计。
- AC-3：移除/停用成员只停本团队非服务账号密钥、个人/其他团队/服务账号/其他成员四类对照不受影响、
  重新添加或重新启用不恢复旧密钥、不触发重载、团队详情状态正确、审计无明文。
- AC-4：分角色页面/对话权限与范围（平台超管两线、绑定组织管理员与启用团队管理员仅页面、普通成员与
  无写权限隐藏且直接提交拒零变化）；产品总监确认（issuecomment-8275065092）的团队成员变更审计
  `scope`：绑定组织管理员 `/api/changes` 与团队时间线可见本组织成员变更、跨组织不可见、团队管理员
  （org_member）无 audit.read 不返回变更来源、团队生命周期审计范围不改、独立团队/解析不到组织为空。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!141"
LAST_TEAM_ADMIN = "至少保留一个启用中的团队管理员"
HASH_SENTINELS = (
    "SENTINEL-HASH-141-A-TEAM",
    "SENTINEL-HASH-141-A-PERSONAL",
    "SENTINEL-HASH-141-A-TEAM2",
    "SENTINEL-HASH-141-A-SA",
    "SENTINEL-HASH-141-B-TEAM",
)
PREFIX_SENTINELS = (
    "SENTINEL-PREFIX-141-A-TEAM",
    "SENTINEL-PREFIX-141-A-PERSONAL",
    "SENTINEL-PREFIX-141-A-TEAM2",
    "SENTINEL-PREFIX-141-A-SA",
    "SENTINEL-PREFIX-141-B-TEAM",
)

STUB_TEMPLATE = r'''#!/usr/bin/env python3
"""#141 测试桩：按网关 admin apply 子进程契约模拟团队成员、团队与组织成员操作及审计。"""
import json
import sqlite3
import sys
from datetime import datetime, timezone

CONFIG_PATH = __CONFIG_PATH__


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def user_row(conn, uid):
    row = conn.execute(
        "SELECT id, tenant_id, enabled, status FROM users WHERE id = ?", (uid,)
    ).fetchone()
    return dict(row) if row else None


def user_enabled(row):
    return bool(row) and bool(row["enabled"]) and str(row["status"]) != "disabled"


def team_row(conn, tid):
    row = conn.execute(
        "SELECT id, tenant_id, organization_id, enabled FROM teams WHERE id = ?", (tid,)
    ).fetchone()
    return dict(row) if row else None


def team_member_row(conn, tid, uid):
    row = conn.execute(
        "SELECT team_id, user_id, role, enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
        (tid, uid),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["enabled"] = bool(data["enabled"])
    return data


def org_member_row(conn, uid, org):
    row = conn.execute(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships "
        "WHERE user_id = ? AND organization_id = ?",
        (uid, org),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["enabled"] = bool(data["enabled"])
    return data


def other_enabled_team_admins(conn, tid, exclude_uid):
    rows = conn.execute(
        "SELECT tm.user_id FROM team_memberships tm JOIN users u ON u.id = tm.user_id "
        "WHERE tm.team_id = ? AND tm.role = 'admin' AND tm.enabled = 1 AND tm.user_id <> ? "
        "AND u.enabled = 1 AND u.status <> 'disabled'",
        (tid, exclude_uid),
    ).fetchall()
    return len(rows)


def was_enabled_team_admin(conn, before, tid, uid):
    if not before or not before["enabled"] or before["role"] != "admin":
        return False
    return user_enabled(user_row(conn, uid))


def build_plan(conn, doc):
    changes = []
    errors = []
    for op in doc.get("ops") or []:
        if not isinstance(op, dict):
            errors.append("操作必须是对象")
            continue
        name = op.get("op") or ""
        if name == "team.member.upsert":
            tid = str(op.get("team_id") or "")
            uid = str(op.get("user_id") or "")
            role = str(op.get("role") or "user")
            enabled = bool(op.get("enabled", True))
            before = team_member_row(conn, tid, uid)
            team = team_row(conn, tid)
            user = user_row(conn, uid)
            if role not in ("admin", "user"):
                errors.append("团队内角色非法：" + role + "（只能是 admin / user）")
            if team is None:
                errors.append("团队不存在：" + tid)
            if user is None:
                errors.append("用户不存在：" + uid)
            if team is not None and user is not None:
                if str(user["tenant_id"]) != str(team["tenant_id"]):
                    errors.append(
                        "团队成员的用户与团队必须在同一个租户（用户 " + uid + " 属于 "
                        + str(user["tenant_id"]) + "，团队 " + tid + " 属于 " + str(team["tenant_id"]) + "）"
                    )
                org_id = team["organization_id"]
                if org_id:
                    member = org_member_row(conn, uid, org_id)
                    if member is None:
                        errors.append(
                            "用户 " + uid + " 还不是团队所属组织 " + str(org_id) + " 的成员，不能加入该团队（先加入组织）"
                        )
                    elif not member["enabled"]:
                        errors.append(
                            "用户 " + uid + " 在团队所属组织 " + str(org_id) + " 的成员关系已停用，不能加入该团队"
                        )
                if before is None and not user_enabled(user):
                    errors.append("用户已停用，不能加入团队：" + uid)
                stays_enabled_admin = enabled and role == "admin"
                if was_enabled_team_admin(conn, before, tid, uid) and not stays_enabled_admin:
                    if other_enabled_team_admins(conn, tid, uid) == 0:
                        errors.append("至少保留一个启用中的团队管理员：" + tid)
            after = {"team_id": tid, "user_id": uid, "role": role, "enabled": enabled}
            changes.append(
                {"op": "team.member.upsert", "id": uid + "@" + tid, "before": before, "after": after}
            )
        elif name == "team.member.remove":
            tid = str(op.get("team_id") or "")
            uid = str(op.get("user_id") or "")
            before = team_member_row(conn, tid, uid)
            if before is None:
                errors.append("团队成员关系不存在：" + uid + "@" + tid)
            elif was_enabled_team_admin(conn, before, tid, uid):
                if other_enabled_team_admins(conn, tid, uid) == 0:
                    errors.append("至少保留一个启用中的团队管理员：" + tid)
            changes.append(
                {"op": "team.member.remove", "id": uid + "@" + tid, "before": before, "after": None}
            )
        elif name == "team.disable":
            tid = str(op.get("id") or "")
            team = team_row(conn, tid)
            if team is None:
                errors.append("团队不存在：" + tid)
            else:
                before = {"id": tid, "organization_id": team["organization_id"], "enabled": bool(team["enabled"])}
                changes.append(
                    {"op": "team.disable", "id": tid, "before": before,
                     "after": {**before, "enabled": False}}
                )
        elif name == "team.enable":
            tid = str(op.get("id") or "")
            team = team_row(conn, tid)
            if team is None:
                errors.append("团队不存在：" + tid)
            else:
                before = {"id": tid, "organization_id": team["organization_id"], "enabled": bool(team["enabled"])}
                changes.append(
                    {"op": "team.enable", "id": tid, "before": before,
                     "after": {**before, "enabled": True}}
                )
        elif name == "team.upsert":
            tid = str(op.get("id") or "")
            team = team_row(conn, tid)
            before = (
                {"id": tid, "organization_id": team["organization_id"], "enabled": bool(team["enabled"])}
                if team
                else None
            )
            after = {"id": tid, "organization_id": op.get("organization_id") or None,
                     "enabled": bool(op.get("enabled", True))}
            changes.append({"op": "team.upsert", "id": tid, "before": before, "after": after})
        elif name == "org.member.upsert":
            uid = str(op.get("user_id") or "")
            org = str(op.get("organization_id") or "")
            role = str(op.get("user_role") or "org_member")
            enabled = bool(op.get("enabled", True))
            user = user_row(conn, uid)
            org_row = conn.execute(
                "SELECT tenant_id FROM organizations WHERE id = ?", (org,)
            ).fetchone()
            if role not in ("org_admin", "org_member"):
                errors.append("组织内角色非法：" + role)
            if user is None:
                errors.append("用户不存在：" + uid)
            if org_row is None:
                errors.append("组织不存在：" + org)
            before = org_member_row(conn, uid, org)
            after = {"user_id": uid, "organization_id": org, "user_role": role, "enabled": enabled}
            changes.append(
                {"op": "org.member.upsert", "id": uid + "@" + org, "before": before, "after": after}
            )
        else:
            errors.append("测试桩不支持的操作：" + str(name))
    return {
        "ok": not errors,
        "mode": "plan",
        "change_id": doc.get("change_id"),
        "replayed": False,
        "exit_code": 0 if not errors else 2,
        "changes": changes,
        "errors": errors,
        "reload_required": False,
    }


def fallback_plan(doc):
    """身份库不可读时仅用于验证管理面审计范围计算不影响计划（管理面只需拿到可确认报告）。"""
    changes = []
    for op in doc.get("ops") or []:
        if not isinstance(op, dict):
            continue
        name = str(op.get("op") or "")
        if name == "team.member.upsert":
            uid = str(op.get("user_id") or "")
            tid = str(op.get("team_id") or "")
            changes.append(
                {"op": name, "id": uid + "@" + tid, "before": None,
                 "after": {"team_id": tid, "user_id": uid, "role": op.get("role") or "user",
                           "enabled": bool(op.get("enabled", True))}}
            )
        elif name == "team.member.remove":
            uid = str(op.get("user_id") or "")
            tid = str(op.get("team_id") or "")
            changes.append({"op": name, "id": uid + "@" + tid, "before": None, "after": None})
    return {
        "ok": True, "mode": "plan", "change_id": doc.get("change_id"), "replayed": False,
        "exit_code": 0, "changes": changes, "errors": [], "reload_required": False,
    }


def single_entry(value):
    if isinstance(value, list):
        return value[0] if value else None
    return value


def execute_ops(conn, ops):
    for op in ops:
        if not isinstance(op, dict):
            continue
        name = op.get("op")
        if name == "team.member.upsert":
            tid = str(op.get("team_id") or "")
            uid = str(op.get("user_id") or "")
            conn.execute(
                "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?) "
                "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
                (tid, uid, str(op.get("role") or "user"), 1 if bool(op.get("enabled", True)) else 0),
            )
            if not bool(op.get("enabled", True)):
                conn.execute(
                    "UPDATE virtual_keys SET enabled = 0 WHERE user_id = ? AND team_id = ? AND is_service_account = 0",
                    (uid, tid),
                )
        elif name == "team.member.remove":
            tid = str(op.get("team_id") or "")
            uid = str(op.get("user_id") or "")
            conn.execute(
                "DELETE FROM team_memberships WHERE team_id = ? AND user_id = ?", (tid, uid)
            )
            conn.execute(
                "UPDATE virtual_keys SET enabled = 0 WHERE user_id = ? AND team_id = ? AND is_service_account = 0",
                (uid, tid),
            )
        elif name == "team.disable":
            conn.execute("UPDATE teams SET enabled = 0 WHERE id = ?", (str(op.get("id") or ""),))
        elif name == "team.enable":
            conn.execute("UPDATE teams SET enabled = 1 WHERE id = ?", (str(op.get("id") or ""),))
        elif name == "team.upsert":
            tid = str(op.get("id") or "")
            exists = conn.execute("SELECT 1 FROM teams WHERE id = ?", (tid,)).fetchone()
            if exists:
                conn.execute(
                    "UPDATE teams SET organization_id = ?, enabled = ? WHERE id = ?",
                    (op.get("organization_id") or None, 1 if bool(op.get("enabled", True)) else 0, tid),
                )
            else:
                conn.execute(
                    "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
                    "VALUES (?, 't1', ?, ?, NULL, NULL, ?)",
                    (tid, op.get("organization_id") or None, tid, 1 if bool(op.get("enabled", True)) else 0),
                )
        elif name == "org.member.upsert":
            conn.execute(
                "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
                "VALUES (?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                "user_role=excluded.user_role, enabled=excluded.enabled",
                (
                    str(op.get("user_id") or ""),
                    str(op.get("organization_id") or ""),
                    str(op.get("user_role") or "org_member"),
                    1 if bool(op.get("enabled", True)) else 0,
                ),
            )


def category_of(doc):
    ops = [str(op.get("op") or "") for op in doc.get("ops") or [] if isinstance(op, dict)]
    prefixes = ("org.", "user.", "team.", "project.", "agent.")
    if ops and all(op.startswith(prefixes) for op in ops):
        return "permission"
    return "config"


def insert_audit(registry, change_id, doc, result, changes_json):
    conn = sqlite3.connect(registry)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS admin_changes ("
            "change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, "
            "source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT, "
            "scope TEXT, detail TEXT, changes_json TEXT)"
        )
        if "affected_orgs" in doc:
            affected = doc.get("affected_orgs") or []
            scope = ",".join(str(org) for org in affected)
        else:
            scope = None
        conn.execute(
            "INSERT OR REPLACE INTO admin_changes "
            "(change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                change_id,
                "hash-" + str(change_id),
                now_iso(),
                doc.get("actor") or "admin",
                doc.get("source_ip") or "",
                doc.get("reason") or "",
                json.dumps(doc.get("ops") or [], ensure_ascii=False),
                result,
                category_of(doc),
                scope,
                "",
                changes_json,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def main():
    config = json.loads(open(CONFIG_PATH, encoding="utf-8").read())
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    registry = argv[argv.index("--registry") + 1]
    keys = argv[argv.index("--keys") + 1] if "--keys" in argv else None
    doc = json.load(sys.stdin)
    with open(config["calls"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    change_id = doc.get("change_id") or "c_unknown"
    conn = None
    try:
        try:
            if keys:
                conn = sqlite3.connect(keys)
                conn.row_factory = sqlite3.Row
                report = build_plan(conn, doc)
            else:
                report = fallback_plan(doc)
        except sqlite3.Error:
            # 身份库不可读（含 connect 打开目录失败）时用兜底计划，仅用于验证管理面审计范围计算。
            report = fallback_plan(doc)
        code = 0 if report["ok"] else 2
        if plan_only:
            report["exit_code"] = code
            sys.stdout.write(json.dumps(report, ensure_ascii=False))
            return code
        if not report["ok"]:
            insert_audit(registry, change_id, doc, "rejected", "[]")
            report["mode"] = "apply"
            report["exit_code"] = code
            sys.stdout.write(json.dumps(report, ensure_ascii=False))
            return code
        execute_ops(conn, doc.get("ops") or [])
        if conn is not None:
            conn.commit()
        diffs = []
        for change in report["changes"]:
            before = change.get("before") or {}
            after = change.get("after") or {}
            diff = {}
            for key in set(before) | set(after):
                if before.get(key) != after.get(key):
                    diff[key] = [before.get(key), after.get(key)]
            diffs.append({"op": change["op"], "id": change["id"], "diff": diff})
        insert_audit(registry, change_id, doc, "applied", json.dumps(diffs, ensure_ascii=False))
        report["mode"] = "apply"
        report["exit_code"] = 0
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 0
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
'''


def _create_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            enabled INTEGER NOT NULL, name TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            login_name TEXT, display_name TEXT, name TEXT,
            enabled INTEGER NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
            enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
            name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
            enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT,
            project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT,
            enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, key_prefix TEXT, expires_at TEXT, created_at TEXT,
            note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT,
            team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部');
        INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部组织');
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-free','t1',NULL,'独立团队',NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-guard','t1','org-a','最后管理员团队',NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-dual','t1','org-a','双管理员团队',NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-race','t1','org-a','并发复查团队',NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm-dual2','t1','org-a','双管理员团队二',NULL,NULL,1);
        INSERT INTO users VALUES ('u-member-a','t1','internal','member-a','成员 A','成员 A',1,'active');
        INSERT INTO users VALUES ('u-member-b','t1','internal','member-b','成员 B','成员 B',1,'active');
        INSERT INTO users VALUES ('u-disabled','t1','internal','disabled','停用用户','停用用户',0,'disabled');
        INSERT INTO users VALUES ('u-orgmember-off','t1','internal','org-off','组织关系停用','组织关系停用',1,'active');
        INSERT INTO users VALUES ('u-other-org','t1','internal','other-org','其他组织','其他组织',1,'active');
        INSERT INTO users VALUES ('u-disabled-existing','t1','internal','disabled-old','存量停用','存量停用',0,'disabled');
        INSERT INTO users VALUES ('u-off-existing','t1','internal','off-old','存量停用关系','存量停用关系',1,'active');
        INSERT INTO users VALUES ('u-guard-admin','t1','internal','guard-admin','唯一管理员','唯一管理员',1,'active');
        INSERT INTO users VALUES ('u-guard-dead','t1','internal','guard-dead','停用管理员','停用管理员',0,'disabled');
        INSERT INTO users VALUES ('u-guard-off','t1','internal','guard-off','停用关系管理员','停用关系管理员',1,'active');
        INSERT INTO users VALUES ('u-guard-member','t1','internal','guard-member','普通成员','普通成员',1,'active');
        INSERT INTO users VALUES ('u-dual-1','t1','internal','dual-1','双管理员一','双管理员一',1,'active');
        INSERT INTO users VALUES ('u-dual-2','t1','internal','dual-2','双管理员二','双管理员二',1,'active');
        INSERT INTO users VALUES ('u-race-1','t1','internal','race-1','并发一','并发一',1,'active');
        INSERT INTO users VALUES ('u-race-2','t1','internal','race-2','并发二','并发二',1,'active');
        INSERT INTO users VALUES ('acct-teama','t1','external','teamadmin-a','团队管理员账号','团队管理员账号',1,'active');
        INSERT INTO users VALUES ('acct-member','t1','external','member-a-act','普通成员账号','普通成员账号',1,'active');
        INSERT INTO organization_memberships VALUES ('u-member-a','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-member-b','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-disabled','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-orgmember-off','org-a','org_member',0);
        INSERT INTO organization_memberships VALUES ('u-other-org','org-b','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-disabled-existing','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-off-existing','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-guard-admin','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-guard-dead','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-guard-off','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-guard-member','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-dual-1','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-dual-2','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-race-1','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-race-2','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acct-orgadmin-a','org-a','org_admin',1);
        INSERT INTO organization_memberships VALUES ('acct-orgadmin-b','org-b','org_admin',1);
        INSERT INTO organization_memberships VALUES ('acct-teama','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acct-member','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acct-intmember','org-a','org_member',1);
        INSERT INTO team_memberships VALUES ('tm-a','acct-teama','admin',1);
        INSERT INTO team_memberships VALUES ('tm-a','acct-member','user',1);
        INSERT INTO team_memberships VALUES ('tm-a','u-member-a','user',1);
        INSERT INTO team_memberships VALUES ('tm-a','u-disabled-existing','user',1);
        INSERT INTO team_memberships VALUES ('tm-a','u-off-existing','user',0);
        INSERT INTO team_memberships VALUES ('tm-guard','u-guard-admin','admin',1);
        INSERT INTO team_memberships VALUES ('tm-guard','u-guard-dead','admin',1);
        INSERT INTO team_memberships VALUES ('tm-guard','u-guard-off','admin',0);
        INSERT INTO team_memberships VALUES ('tm-guard','u-guard-member','user',1);
        INSERT INTO team_memberships VALUES ('tm-dual','u-dual-1','admin',1);
        INSERT INTO team_memberships VALUES ('tm-dual','u-dual-2','admin',1);
        INSERT INTO team_memberships VALUES ('tm-dual2','u-dual-1','admin',1);
        INSERT INTO team_memberships VALUES ('tm-dual2','u-dual-2','admin',1);
        INSERT INTO team_memberships VALUES ('tm-race','u-race-1','admin',1);
        INSERT INTO team_memberships VALUES ('tm-race','u-race-2','admin',1);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, is_service_account)
            VALUES ('k-a-team','t1','SENTINEL-HASH-141-A-TEAM',1,'SENTINEL-PREFIX-141-A-TEAM','u-member-a','org-a','tm-a',0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, is_service_account)
            VALUES ('k-a-personal','t1','SENTINEL-HASH-141-A-PERSONAL',1,'SENTINEL-PREFIX-141-A-PERSONAL','u-member-a','org-a',NULL,0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, is_service_account)
            VALUES ('k-a-team2','t1','SENTINEL-HASH-141-A-TEAM2',1,'SENTINEL-PREFIX-141-A-TEAM2','u-member-a','org-a','tm-a2',0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, is_service_account)
            VALUES ('k-a-sa','t1','SENTINEL-HASH-141-A-SA',1,'SENTINEL-PREFIX-141-A-SA','u-member-a','org-a','tm-a',1);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, is_service_account)
            VALUES ('k-b-team','t1','SENTINEL-HASH-141-B-TEAM',1,'SENTINEL-PREFIX-141-B-TEAM','u-member-b','org-a','tm-a',0);
        """
    )
    conn.commit()
    conn.close()


class TeamMemberMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.admin = self.root / "admin.db"
        self.registry = self.root / "reg.db"
        self.keys = self.root / "keys.db"
        self.usage = self.root / "usage.db"
        self.config_path = self.root / "stub-config.json"
        self.calls_path = self.root / "gateway-calls.jsonl"
        self.stub_path = self.root / "fake_gateway.py"

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        _create_keys_db(self.keys)

        def add_account(login: str, kind: str, role: str | None = None, account_id: str | None = None) -> str:
            account, _ = self.store.create_account(
                login, kind, login, created_by="bootstrap", account_id=account_id, invite=False
            )
            if role:
                self.perm.set_role(account["id"], role, updated_by="test")
            return account["id"]

        self.root_id = add_account("root141", "internal", "platform_admin", account_id="acct-root141")
        add_account("orgadmin-a", "external", account_id="acct-orgadmin-a")
        add_account("orgadmin-b", "external", account_id="acct-orgadmin-b")
        add_account("teamadmin-a", "external", account_id="acct-teama")
        add_account("member-a", "external", account_id="acct-member")
        add_account("readonly141", "internal", "internal_readonly", account_id="acct-readonly")
        add_account("ops141", "internal", "ops", account_id="acct-ops")
        add_account("cost141", "internal", "cost_admin", account_id="acct-cost")
        add_account("intmember141", "internal", "internal_member", account_id="acct-intmember")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT,
                source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT,
                scope TEXT, detail TEXT, changes_json TEXT
            );
            """
        )
        conn.commit()
        conn.close()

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
        conn.commit()
        conn.close()

        self.config_path.write_text(json.dumps({"calls": str(self.calls_path)}), encoding="utf-8")
        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.config_path))),
            encoding="utf-8",
        )
        self.stub_path.chmod(0o755)

        self.session_ctx = self._ctx(self.root_id, "root141", "internal")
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

    def _role_of(self, account_id: str | None) -> str | None:
        if not account_id:
            return None
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine", "internal_member"):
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
            "session_id": "sess-141-" + login,
        }

    def _use(self, account_id: str, login: str, kind: str = "external") -> None:
        self.session_ctx = self._ctx(account_id, login, kind)

    def _use_root(self) -> None:
        self.session_ctx = self._ctx(self.root_id, "root141", "internal")

    def _calls(self) -> list[dict]:
        if not self.calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _audit_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute("SELECT * FROM admin_changes ORDER BY rowid").fetchall()
            ]
        finally:
            conn.close()

    def _keys_rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.keys)
        try:
            return [tuple(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def _exec_keys(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _team_member(self, team_id: str, user_id: str):
        rows = self._keys_rows(
            "SELECT role, enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
            (team_id, user_id),
        )
        return rows[0] if rows else None

    def _keys_state(self) -> list[tuple]:
        return self._keys_rows("SELECT id, enabled FROM virtual_keys ORDER BY id")

    def _state_snapshot(self) -> dict:
        return {
            "team_memberships": self._keys_rows(
                "SELECT team_id, user_id, role, enabled FROM team_memberships ORDER BY team_id, user_id"
            ),
            "organization_memberships": self._keys_rows(
                "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id, organization_id"
            ),
            "teams": self._keys_rows("SELECT id, organization_id, enabled FROM teams ORDER BY id"),
            "keys": self._keys_state(),
            "audit": self._audit_rows(),
        }

    def _assert_no_sensitive(self, text: str) -> None:
        for sentinel in HASH_SENTINELS + PREFIX_SENTINELS + ("sk-sentinel-141",):
            self.assertNotIn(sentinel, text, "响应/审计不得出现密钥哈希、前缀或明文哨兵")

    async def _plan(self, ops: list[dict], *, reason: str = "测试变更", form: dict | None = None):
        payload: dict = {"ops": ops, "reason": reason}
        if form is not None:
            payload["form"] = form
        return await self.client.post("/api/change/plan", json=payload)

    async def _apply(self, token: str):
        return await self.client.post("/api/change/apply", json={"change_token": token})

    async def _plan_and_apply(self, ops: list[dict], *, reason: str = "测试变更", form: dict | None = None):
        planned = await self._plan(ops, reason=reason, form=form)
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"].get("errors"))
        token = body.get("change_token")
        self.assertTrue(token, body)
        applied = await self._apply(token)
        return planned, applied

    # ── AC-1：页面与对话添加 / 改角色 / 启停 / 移除 ──────────────────────────

    async def test_ac1_platform_admin_team_member_lifecycle_cancel_no_change_and_repeat_add_updates(self):
        before = self._state_snapshot()
        ops = [
            {
                "op": "team.member.upsert",
                "team_id": "tm-a",
                "user_id": "u-member-b",
                "role": "user",
                "enabled": True,
            }
        ]
        page = await self._plan(ops, reason="页面添加团队成员")
        self.assertEqual(page.status_code, 200, page.text)
        page_body = page.json()
        self.assertTrue(page_body["report"]["ok"], page_body["report"].get("errors"))
        self.assertEqual(page_body["report"]["reload_required"], False, "身份库改动不需要重载")
        self.assertFalse(page_body["reauth"]["required"])
        self.assertEqual(page_body["report"]["changes"][0]["id"], "u-member-b@tm-a")
        self.assertTrue(page_body.get("change_token"))

        chat = await self._plan(
            ops,
            reason="对话添加团队成员",
            form={
                "kind": "team_member_upsert",
                "values": {
                    "team_id": "tm-a",
                    "user_id": "u-member-b",
                    "role": "user",
                    "enabled": "true",
                },
            },
        )
        self.assertEqual(chat.status_code, 200, chat.text)
        chat_body = chat.json()
        self.assertTrue(chat_body["report"]["ok"], chat_body["report"].get("errors"))
        self.assertEqual(page_body["report"]["changes"], chat_body["report"]["changes"], "两线改动一致")
        self.assertEqual(page_body["impact"], chat_body["impact"], "两线影响面一致")
        self.assertEqual(self._state_snapshot(), before, "预览后取消零变化")

        applied = await self._apply(page_body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertTrue(applied_body["report"]["ok"])
        self.assertFalse(applied_body["reload"]["called"], "身份库改动不调用重载")
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self._team_member("tm-a", "u-member-b"), ("user", 1))

        audit = self._audit_rows()
        self.assertEqual(len(audit), 1, "成功操作记一条审计")
        self.assertEqual(audit[0]["result"], "applied")
        self.assertEqual(audit[0]["category"], "permission")
        self.assertIn("team.member.upsert", audit[0]["ops_json"])
        self.assertIn("role", audit[0]["changes_json"])
        self.assertIn("enabled", audit[0]["changes_json"])
        self._assert_no_sensitive(json.dumps(audit, ensure_ascii=False))

        # 重复添加已有成员按修改处理：同一成员关系更新角色，不新增行。
        count_before = len(
            self._keys_rows("SELECT 1 FROM team_memberships WHERE team_id = 'tm-a'")
        )
        repeat_plan = await self._plan(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-member-a",
                    "role": "admin",
                    "enabled": True,
                }
            ],
            reason="重复添加改角色",
        )
        repeat_body = repeat_plan.json()
        self.assertTrue(repeat_body["report"]["ok"], repeat_body["report"].get("errors"))
        self.assertEqual(repeat_body["report"]["changes"][0]["id"], "u-member-a@tm-a")
        repeat_apply = await self._apply(repeat_body["change_token"])
        self.assertEqual(repeat_apply.status_code, 200, repeat_apply.text)
        self.assertEqual(self._team_member("tm-a", "u-member-a"), ("admin", 1))
        self.assertEqual(
            len(self._keys_rows("SELECT 1 FROM team_memberships WHERE team_id = 'tm-a'")),
            count_before,
            "重复添加不新增成员行",
        )

        # 绑定组织管理员与启用团队管理员页面线同样可维护本团队，且无 ChatUI 入口。
        self._use("acct-orgadmin-a", "orgadmin-a")
        _, org_apply = await self._plan_and_apply(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-member-b",
                    "role": "admin",
                    "enabled": True,
                }
            ],
            reason="组织管理员改角色",
        )
        self.assertEqual(org_apply.status_code, 200, org_apply.text)
        self.assertEqual(org_apply.json()["exit_code"], 0)
        self.assertEqual(self._team_member("tm-a", "u-member-b"), ("admin", 1))
        denied_chat = await self.client.get("/api/chat/info")
        self.assertEqual(denied_chat.status_code, 403, "绑定组织管理员无 ChatUI 入口")
        self.assertEqual(denied_chat.json().get("action"), "chat.use")

        self._use("acct-teama", "teamadmin-a")
        _, team_apply = await self._plan_and_apply(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-member-b",
                    "role": "user",
                    "enabled": True,
                }
            ],
            reason="团队管理员改角色",
        )
        self.assertEqual(team_apply.status_code, 200, team_apply.text)
        self.assertEqual(self._team_member("tm-a", "u-member-b"), ("user", 1))
        self.assertEqual((await self.client.get("/api/chat/info")).status_code, 403, "团队管理员无 ChatUI 入口")

        self._use_root()
        platform_chat = await self.client.get("/api/chat/info")
        self.assertEqual(platform_chat.status_code, 200, platform_chat.text)
        tools = platform_chat.json().get("tools") or []
        self.assertIn("propose_team_member_upsert", tools)
        self.assertIn("propose_team_member_remove", tools)

    async def test_ac1_disabled_and_illegal_users_rejected_in_preview_with_zero_change(self):
        self._use_root()
        before = self._state_snapshot()
        cases = [
            ("u-disabled", "用户已停用，不能加入团队：u-disabled"),
            ("u-other-org", "还不是团队所属组织 org-a 的成员"),
            ("u-orgmember-off", "成员关系已停用"),
            ("u-ghost-141", "用户不存在：u-ghost-141"),
        ]
        for user_id, expected in cases:
            with self.subTest(user_id=user_id):
                response = await self._plan(
                    [
                        {
                            "op": "team.member.upsert",
                            "team_id": "tm-a",
                            "user_id": user_id,
                            "role": "user",
                            "enabled": True,
                        }
                    ],
                    reason="非法成员提交",
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertFalse(body["report"]["ok"], body)
                self.assertEqual(body["report"]["exit_code"], 2)
                self.assertIn(expected, "；".join(body["report"]["errors"]))
                self.assertIsNone(body.get("change_token"), "预览被拒不得签发确认令牌")
        self.assertEqual(self._state_snapshot(), before, "预览拒绝零落库、零审计")
        self.assertTrue(all(call["plan"] for call in self._calls()), "确认前只允许只读预览")

        # 独立团队按既有规则：不要求组织成员关系，可添加其他组织的启用用户。
        _, free_apply = await self._plan_and_apply(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-free",
                    "user_id": "u-other-org",
                    "role": "user",
                    "enabled": True,
                }
            ],
            reason="独立团队添加成员",
        )
        self.assertEqual(free_apply.status_code, 200, free_apply.text)
        self.assertEqual(free_apply.json()["exit_code"], 0)
        self.assertEqual(self._team_member("tm-free", "u-other-org"), ("user", 1))

        # 已有停用用户的存量成员关系：改角色、停用、启用、移除均放行（仅新加入拒绝）。
        for ops in (
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-disabled-existing",
                    "role": "admin",
                    "enabled": True,
                }
            ],
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-disabled-existing",
                    "role": "user",
                    "enabled": False,
                }
            ],
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-disabled-existing",
                    "role": "user",
                    "enabled": True,
                }
            ],
            [{"op": "team.member.remove", "team_id": "tm-a", "user_id": "u-disabled-existing"}],
        ):
            with self.subTest(ops=ops[0]):
                _, applied = await self._plan_and_apply(ops, reason="维护存量停用成员")
                self.assertEqual(applied.status_code, 200, applied.text)
                self.assertEqual(applied.json()["exit_code"], 0, applied.text)
        self.assertIsNone(self._team_member("tm-a", "u-disabled-existing"))

    async def test_ac1_ac3_team_member_form_copy_and_no_early_interception(self):
        self._use_root()
        upsert_desc = chat_write.WRITE_KINDS["team_member_upsert"]["description"]
        remove_desc = chat_write.WRITE_KINDS["team_member_remove"]["description"]

        # 对话表单与预填不提前拦截存在性/停用，统一由预览拒绝。
        for user_id, args in (
            ("u-disabled", {"team_id": "tm-a", "user_id": "u-disabled"}),
            ("u-ghost-141", {"team_id": "tm-a", "user_id": "u-ghost-141"}),
        ):
            proposed = chat_write.propose("team_member_upsert", args)
            self.assertTrue(proposed["ok"], (user_id, proposed))
            self.assertIsNotNone(proposed.get("prefill"), user_id)
        self.assertEqual(
            chat_write.validate_values(
                "team_member_upsert",
                {"team_id": "tm-a", "user_id": "u-disabled", "role": "user", "enabled": True},
            ),
            [],
            "表单校验不得提前拒绝停用用户",
        )
        existing_disabled = chat_write.propose(
            "team_member_upsert", {"team_id": "tm-a", "user_id": "u-off-existing"}
        )
        self.assertTrue(existing_disabled["ok"], existing_disabled)
        self.assertIs(existing_disabled["prefill"]["enabled"], False, "既有停用成员关系预填保持 disabled")

        validated = await self.client.post(
            "/api/forms/validate",
            json={
                "kind": "team_member_upsert",
                "values": {
                    "team_id": "tm-a",
                    "user_id": "u-disabled",
                    "role": "user",
                    "enabled": "true",
                },
            },
        )
        self.assertEqual(validated.status_code, 200, validated.text)
        self.assertTrue(validated.json().get("ok"), validated.text)


        self.assertTrue(
            any(word in upsert_desc for word in ("重复添加", "按修改", "不新增")),
            f"team_member_upsert 说明应提示重复添加按修改处理：{upsert_desc}",
        )
        self.assertIn("停用", upsert_desc, f"team_member_upsert 说明应提示停用用户规则：{upsert_desc}")
        self.assertIn("新加入", upsert_desc, f"team_member_upsert 说明应区分仅新加入拒绝：{upsert_desc}")
        self.assertTrue(
            any(word in upsert_desc for word in ("已有", "存量")),
            f"team_member_upsert 说明应写明已有成员关系仍可改角色/启停/移除：{upsert_desc}",
        )
        for label, text in (("team_member_upsert", upsert_desc), ("team_member_remove", remove_desc)):
            self.assertIn("至少保留一个启用中的团队管理员", text, f"{label} 说明应提示最后管理员：{text}")
            self.assertIn("服务账号", text, f"{label} 说明应提示密钥级联范围：{text}")
            self.assertIn("密钥", text, f"{label} 说明应提示密钥级联：{text}")
            self.assertTrue(
                any(word in text for word in ("不恢复", "不会恢复", "不会自动恢复")),
                f"{label} 说明应提示重新加入/启用不恢复旧密钥：{text}",
            )
            self.assertIn("停用", text, f"{label} 说明应提示停用规则：{text}")

    # ── AC-2：最后一名启用团队管理员保护 ────────────────────────────────────

    async def test_ac2_last_enabled_team_admin_three_paths_two_lines_and_dual_admin(self):
        self._use_root()
        reject_ops = [
            [{"op": "team.member.remove", "team_id": "tm-guard", "user_id": "u-guard-admin"}],
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-guard",
                    "user_id": "u-guard-admin",
                    "role": "user",
                    "enabled": True,
                }
            ],
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-guard",
                    "user_id": "u-guard-admin",
                    "role": "admin",
                    "enabled": False,
                }
            ],
        ]
        before = self._state_snapshot()
        for index, ops in enumerate(reject_ops):
            with self.subTest(index=index):
                page = await self._plan(ops, reason="最后管理员页面提交")
                self.assertEqual(page.status_code, 200, page.text)
                body = page.json()
                self.assertFalse(body["report"]["ok"], body)
                self.assertEqual(body["report"]["exit_code"], 2)
                self.assertIn(LAST_TEAM_ADMIN + "：tm-guard", "；".join(body["report"]["errors"]))
                self.assertIsNone(body.get("change_token"))
                form = None
                if ops[0]["op"] == "team.member.upsert":
                    form = {
                        "kind": "team_member_upsert",
                        "values": {
                            "team_id": "tm-guard",
                            "user_id": "u-guard-admin",
                            "role": ops[0]["role"],
                            "enabled": "false" if ops[0]["enabled"] is False else "true",
                        },
                    }
                else:
                    form = {
                        "kind": "team_member_remove",
                        "values": {"team_id": "tm-guard", "user_id": "u-guard-admin"},
                    }
                chat = await self._plan(ops, reason="最后管理员对话提交", form=form)
                self.assertEqual(chat.status_code, 200, chat.text)
                chat_body = chat.json()
                self.assertFalse(chat_body["report"]["ok"], chat_body)
                self.assertIn(LAST_TEAM_ADMIN, "；".join(chat_body["report"]["errors"]))
                self.assertIsNone(chat_body.get("change_token"))
        self.assertEqual(self._state_snapshot(), before, "拒绝后成员关系与审计零变化")
        self.assertEqual(self._audit_rows(), [], "预览拒绝不产生成功审计")

        # 组织管理员页面提交拒绝口径一致；团队管理员提交移除自己（唯一启用管理员）同拒。
        self._use("acct-orgadmin-a", "orgadmin-a")
        org_reject = await self._plan(reject_ops[0], reason="组织管理员移除最后管理员")
        self.assertFalse(org_reject.json()["report"]["ok"])
        self.assertIn(LAST_TEAM_ADMIN, "；".join(org_reject.json()["report"]["errors"]))
        self._use("acct-teama", "teamadmin-a")
        team_reject = await self._plan(
            [{"op": "team.member.remove", "team_id": "tm-a", "user_id": "acct-teama"}],
            reason="团队管理员移除自己",
        )
        self.assertFalse(team_reject.json()["report"]["ok"])
        self.assertIn(LAST_TEAM_ADMIN + "：tm-a", "；".join(team_reject.json()["report"]["errors"]))
        self.assertEqual(self._team_member("tm-a", "acct-teama"), ("admin", 1))

        # 双管理员对照：允许移除其中一名；另一组允许降级其中一名。
        self._use_root()
        _, removed = await self._plan_and_apply(
            [{"op": "team.member.remove", "team_id": "tm-dual", "user_id": "u-dual-1"}],
            reason="双管理员移除一名",
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json()["exit_code"], 0, removed.text)
        self.assertIsNone(self._team_member("tm-dual", "u-dual-1"))
        self.assertEqual(self._team_member("tm-dual", "u-dual-2"), ("admin", 1))

        _, demoted = await self._plan_and_apply(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-dual2",
                    "user_id": "u-dual-2",
                    "role": "user",
                    "enabled": True,
                }
            ],
            reason="双管理员降级一名",
        )
        self.assertEqual(demoted.status_code, 200, demoted.text)
        self.assertEqual(demoted.json()["exit_code"], 0, demoted.text)
        self.assertEqual(self._team_member("tm-dual2", "u-dual-2"), ("user", 1))
        self.assertEqual(self._team_member("tm-dual2", "u-dual-1"), ("admin", 1))

        # 应用时并发复查：预览后另一名管理员被停用，应用按被拒绝处理并记 rejected 审计、零变化。
        planned = await self._plan(
            [{"op": "team.member.remove", "team_id": "tm-race", "user_id": "u-race-1"}],
            reason="并发复查准备",
        )
        token = planned.json()["change_token"]
        self.assertTrue(token)
        self._exec_keys(
            "UPDATE team_memberships SET enabled = 0 WHERE team_id = 'tm-race' AND user_id = 'u-race-2'"
        )
        raced = await self._apply(token)
        self.assertEqual(raced.status_code, 422, raced.text)
        self.assertEqual(raced.json()["exit_code"], 2)
        self.assertIn(LAST_TEAM_ADMIN, "；".join(raced.json()["report"]["errors"]))
        self.assertEqual(self._team_member("tm-race", "u-race-1"), ("admin", 1), "应用拒绝零落库")
        audits = self._audit_rows()
        self.assertEqual(audits[-1]["result"], "rejected")
        self.assertIn("tm-race", audits[-1]["ops_json"])

        # 成功操作审计可查且无敏感信息。
        applied_audits = [row for row in self._audit_rows() if row["result"] == "applied"]
        self.assertTrue(applied_audits)
        self.assertEqual(applied_audits[-1]["category"], "permission")
        self._assert_no_sensitive(json.dumps(self._audit_rows(), ensure_ascii=False))

    # ── AC-3：成员密钥级联（管理面链路与团队详情状态；数据面立即失败由 Rust 用例守卫） ──

    async def test_ac3_remove_and_disable_cascade_only_team_keys_readd_keeps_old_disabled_and_audit_clean(self):
        self._use_root()
        initial_keys = dict(self._keys_state())
        self.assertEqual(initial_keys["k-a-team"], 1)
        self.assertEqual(initial_keys["k-a-sa"], 1)

        # 移除成员：只停本团队非服务账号密钥，不重载。
        _, removed = await self._plan_and_apply(
            [{"op": "team.member.remove", "team_id": "tm-a", "user_id": "u-member-a"}],
            reason="移除成员",
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json()["exit_code"], 0)
        self.assertFalse(removed.json()["reload"]["called"], "移除成员不触发重载")
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertIsNone(self._team_member("tm-a", "u-member-a"))
        keys = dict(self._keys_state())
        self.assertEqual(keys["k-a-team"], 0, "本团队非服务账号密钥停用")
        for kept in ("k-a-personal", "k-a-team2", "k-a-sa", "k-b-team"):
            self.assertEqual(keys[kept], 1, f"{kept} 不受影响")

        # 团队详情成员与密钥状态正确，响应与审计无明文/哈希哨兵。
        self._use("acct-orgadmin-a", "orgadmin-a")
        detail = await self.client.get("/api/teams/tm-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        payload = detail.json()
        self.assertNotIn("u-member-a", {m["user_id"] for m in payload["members"]})
        key_status = {k["id"]: k["enabled"] for k in payload["keys"]}
        self.assertEqual(key_status["k-a-team"], False)
        self.assertEqual(key_status["k-a-sa"], True)
        self.assertEqual(key_status["k-b-team"], True)
        self.assertNotIn("key_hash", json.dumps(payload, ensure_ascii=False))
        self._assert_no_sensitive(json.dumps(payload, ensure_ascii=False))
        self._assert_no_sensitive(json.dumps(self._audit_rows(), ensure_ascii=False))

        # 重新添加成员关系：旧的本团队密钥仍不可用。
        self._use_root()
        _, readded = await self._plan_and_apply(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-member-a",
                    "role": "user",
                    "enabled": True,
                }
            ],
            reason="重新添加成员",
        )
        self.assertEqual(readded.status_code, 200, readded.text)
        self.assertEqual(self._team_member("tm-a", "u-member-a"), ("user", 1))
        self.assertEqual(dict(self._keys_state())["k-a-team"], 0, "重新加入不恢复旧密钥")

        # 停用成员关系：只停本团队密钥；重新启用不恢复。
        keys_before_disable = dict(self._keys_state())
        self.assertEqual(keys_before_disable["k-b-team"], 1)
        _, disabled = await self._plan_and_apply(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-member-b",
                    "role": "user",
                    "enabled": False,
                }
            ],
            reason="停用成员关系",
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        keys = dict(self._keys_state())
        self.assertEqual(keys["k-b-team"], 0, "停用成员关系停用其本团队非服务账号密钥")
        for kept in ("k-a-personal", "k-a-team2", "k-a-sa", "k-a-team"):
            self.assertEqual(keys[kept], keys_before_disable[kept], f"{kept} 不受停用成员 b 影响")
        _, reenabled = await self._plan_and_apply(
            [
                {
                    "op": "team.member.upsert",
                    "team_id": "tm-a",
                    "user_id": "u-member-b",
                    "role": "user",
                    "enabled": True,
                }
            ],
            reason="重新启用成员关系",
        )
        self.assertEqual(reenabled.status_code, 200, reenabled.text)
        self.assertEqual(self._team_member("tm-a", "u-member-b"), ("user", 1))
        self.assertEqual(dict(self._keys_state())["k-b-team"], 0, "重新启用不恢复旧密钥")
        self._assert_no_sensitive(json.dumps(self._audit_rows(), ensure_ascii=False))

    # ── AC-4：权限与范围边界 ────────────────────────────────────────────────

    async def test_ac4_role_scope_and_no_chat_entry_denial_zero_change(self):
        # 权限矩阵未改：组织角色无 chat.use、org_member 无 audit.read。
        self.assertFalse(perm.evaluate("org_admin", "chat.use").allowed)
        self.assertFalse(perm.evaluate("org_member", "chat.use").allowed)
        self.assertTrue(perm.evaluate("org_admin", "audit.read", bound=True).allowed)
        self.assertIs(perm.audit_filter_for("org_member"), False)
        self.assertTrue(perm.evaluate("org_admin", "team.write", bound=True).allowed)
        self.assertTrue(perm.evaluate("org_member", "team.write", bound=True).allowed)

        self._use_root()
        self.assertEqual((await self.client.get("/api/chat/info")).status_code, 200, "平台超管两线可用")
        all_teams = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-other-org", "role": "user", "enabled": True}],
            reason="平台超管全量",
        )
        self.assertEqual(all_teams.status_code, 200)

        # 绑定组织管理员：本组织团队成功；跨组织与不存在团队同为 403 且提示不泄露存在性；无 ChatUI。
        self._use("acct-orgadmin-a", "orgadmin-a")
        _, ok = await self._plan_and_apply(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
            reason="本组织团队",
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["exit_code"], 0)
        cross = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-other-org", "role": "user", "enabled": True}],
            reason="跨组织团队",
        )
        ghost = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-ghost-141", "user_id": "u-other-org", "role": "user", "enabled": True}],
            reason="不存在团队",
        )
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(ghost.status_code, 403, ghost.text)
        self.assertEqual(cross.json(), ghost.json(), "跨组织与不存在团队返回同一提示，不泄露存在性")
        denied_chat = await self.client.get("/api/chat/info")
        self.assertEqual(denied_chat.status_code, 403)
        self.assertEqual(denied_chat.json().get("action"), "chat.use")

        # 启用团队管理员：仅本管理团队成员可维护，其他团队与团队本身修改被拒，无 ChatUI。
        self._use("acct-teama", "teamadmin-a")
        _, team_ok = await self._plan_and_apply(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
            reason="团队管理员维护本团队",
        )
        self.assertEqual(team_ok.status_code, 200, team_ok.text)
        self.assertEqual(team_ok.json()["exit_code"], 0)
        other_team = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-member-b", "role": "user", "enabled": True}],
            reason="团队管理员跨团队",
        )
        self.assertEqual(other_team.status_code, 403, other_team.text)
        for lifecycle_op in (
            {"op": "team.upsert", "id": "tm-a", "organization_id": "org-a", "enabled": True},
            {"op": "team.disable", "id": "tm-a"},
            {"op": "team.delete", "id": "tm-a"},
        ):
            with self.subTest(op=lifecycle_op["op"]):
                denied = await self._plan([lifecycle_op], reason="团队管理员改团队本身")
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertIn("只有平台超管或组织管理员可以维护团队本身", denied.json().get("message", ""))
        self.assertEqual((await self.client.get("/api/chat/info")).status_code, 403)

        # 普通成员（组织成员而非团队管理员）：直接提交成员写操作被拒且零变化。
        before = self._state_snapshot()
        self._use("acct-member", "member-a")
        member_denied = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
            reason="普通成员直接提交",
        )
        self.assertEqual(member_denied.status_code, 403, member_denied.text)
        self.assertIn("只有启用中的团队管理员", member_denied.json().get("message", ""))

        # 无写权限账号：直接提交 403 action=team.write，零落库零网关调用。
        calls_before = len(self._calls())
        for account_id, login, kind in (
            ("acct-readonly", "readonly141", "internal"),
            ("acct-ops", "ops141", "internal"),
            ("acct-cost", "cost141", "internal"),
            ("acct-intmember", "intmember141", "internal"),
        ):
            with self.subTest(account=account_id):
                self._use(account_id, login, kind)
                denied = await self._plan(
                    [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
                    reason="无写权限直接提交",
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("action"), "team.write")
        self.assertEqual(self._state_snapshot(), before, "越权与无权限拒绝零变化")
        self.assertEqual(len(self._calls()), calls_before, "范围/权限拒绝不调用网关")

    async def test_ac4_audit_scope_visible_to_bound_org_admin_timeline_and_hidden_cross_org(self):
        self._use_root()
        plan, applied = await self._plan_and_apply(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
            reason="团队成员变更范围验证",
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        change_id_a = applied.json()["change_id"]
        calls = self._calls()
        self.assertEqual(calls[-1]["doc"].get("affected_orgs"), ["org-a"], "成员变更解析团队所属组织写入 affected_orgs")
        self.assertEqual(plan.json()["impact"]["organizations"], [], "不改影响面展示语义")
        audits = {row["change_id"]: row for row in self._audit_rows()}
        self.assertEqual(audits[change_id_a]["scope"], "org-a", "成员变更审计 scope 为团队所属组织")
        self.assertEqual(audits[change_id_a]["category"], "permission")

        # 绑定组织管理员 org-a：/api/changes 与团队时间线可见本组织成员变更。
        self._use("acct-orgadmin-a", "orgadmin-a")
        changes = await self.client.get("/api/changes")
        self.assertEqual(changes.status_code, 200, changes.text)
        rows = {row["change_id"]: row for row in changes.json()["changes"]}
        self.assertIn(change_id_a, rows)
        self.assertEqual(rows[change_id_a]["scope"], ["org-a"])
        team = await self.client.get("/api/teams/tm-a")
        self.assertEqual(team.status_code, 200, team.text)
        timeline = team.json()["timeline"]
        change_events = [e for e in timeline if e.get("source") == "change"]
        self.assertTrue(
            any(e.get("change_id") == change_id_a and "team.member.upsert" in (e.get("ops") or []) for e in change_events),
            change_events,
        )

        # 跨组织不可见：org-b 团队变更只给 org-b 绑定组织管理员看；org-a 管理员看不到也读不到团队详情。
        self._use_root()
        _, applied_b = await self._plan_and_apply(
            [{"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-other-org", "role": "user", "enabled": True}],
            reason="跨组织团队变更",
        )
        self.assertEqual(applied_b.status_code, 200, applied_b.text)
        change_id_b = applied_b.json()["change_id"]
        self.assertEqual(
            {row["change_id"]: row["scope"] for row in self._audit_rows()}[change_id_b],
            "org-b",
        )
        self._use("acct-orgadmin-a", "orgadmin-a")
        rows_a = {row["change_id"] for row in (await self.client.get("/api/changes")).json()["changes"]}
        self.assertNotIn(change_id_b, rows_a, "跨组织成员变更不可见")
        cross_team = await self.client.get("/api/teams/tm-b")
        ghost_team = await self.client.get("/api/teams/tm-ghost-141")
        self.assertEqual(cross_team.status_code, 404)
        self.assertEqual(cross_team.json(), ghost_team.json(), "跨组织团队详情与不存在团队同响应")
        self._use("acct-orgadmin-b", "orgadmin-b")
        rows_b = {row["change_id"] for row in (await self.client.get("/api/changes")).json()["changes"]}
        self.assertIn(change_id_b, rows_b)
        timeline_b = (await self.client.get("/api/teams/tm-b")).json()["timeline"]
        self.assertTrue(any(e.get("change_id") == change_id_b for e in timeline_b if e.get("source") == "change"))

        # 团队管理员（org_member）无 audit.read：不返回变更来源，变更记录页 403。
        self._use("acct-teama", "teamadmin-a")
        team_admin_changes = await self.client.get("/api/changes")
        self.assertEqual(team_admin_changes.status_code, 403)
        self.assertEqual(team_admin_changes.json().get("action"), "audit.read")
        team_admin_detail = await self.client.get("/api/teams/tm-a")
        self.assertEqual(team_admin_detail.status_code, 200, team_admin_detail.text)
        self.assertFalse(
            [e for e in team_admin_detail.json()["timeline"] if e.get("source") == "change"],
            "团队管理员无 audit.read 不返回变更来源",
        )

        # #484 确认①（issuecomment-8287247222，2027-01-02）：团队生命周期四类操作补 scope 为团队所属组织，
        # 绑定组织管理员 /api/changes 与团队时间线可见、跨组织不可见；team.member.* 口径不变。
        self._use_root()
        _, lifecycle = await self._plan_and_apply(
            [{"op": "team.disable", "id": "tm-a"}], reason="团队生命周期审计范围补齐"
        )
        self.assertEqual(lifecycle.status_code, 200, lifecycle.text)
        self.assertEqual(lifecycle.json()["exit_code"], 0)
        self.assertEqual(
            self._calls()[-1]["doc"].get("affected_orgs"), ["org-a"], "团队生命周期操作写入团队所属组织"
        )
        lifecycle_id = lifecycle.json()["change_id"]
        lifecycle_row = {row["change_id"]: row for row in self._audit_rows()}[lifecycle_id]
        self.assertEqual(lifecycle_row["scope"], "org-a")
        self._use("acct-orgadmin-a", "orgadmin-a")
        rows_a = {row["change_id"] for row in (await self.client.get("/api/changes")).json()["changes"]}
        self.assertIn(lifecycle_id, rows_a, "团队生命周期审计对本组织绑定组织管理员可见")
        lifecycle_timeline = (await self.client.get("/api/teams/tm-a")).json()["timeline"]
        self.assertTrue(
            any(
                event.get("source") == "change"
                and event.get("change_id") == lifecycle_id
                and "team.disable" in (event.get("ops") or [])
                for event in lifecycle_timeline
            ),
            lifecycle_timeline,
        )
        self._use("acct-orgadmin-b", "orgadmin-b")
        rows_b = {row["change_id"] for row in (await self.client.get("/api/changes")).json()["changes"]}
        self.assertNotIn(lifecycle_id, rows_b, "团队生命周期审计跨组织不可见")

    async def test_ac1_ac4_audit_scope_merges_multi_team_mixed_independent_unavailable_and_unreadable(self):
        self._use_root()
        # 多团队成员操作：并集去重排序。
        multi = await self._plan(
            [
                {"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True},
                {"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-other-org", "role": "user", "enabled": True},
            ],
            reason="多团队成员变更",
        )
        self.assertEqual(multi.status_code, 200, multi.text)
        self.assertTrue(multi.json()["report"]["ok"], multi.json()["report"].get("errors"))
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-a", "org-b"])
        self.assertEqual(multi.json()["impact"]["organizations"], [], "纯团队成员变更不改变影响面展示")

        # 混合操作：保留 impact 原有组织并并入团队所属组织（去重合并，不覆盖）。
        mixed = await self._plan(
            [
                {"op": "org.member.upsert", "user_id": "u-member-b", "organization_id": "org-a", "user_role": "org_member", "enabled": True},
                {"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-other-org", "role": "user", "enabled": True},
            ],
            reason="混合组织与团队成员变更",
        )
        self.assertEqual(mixed.status_code, 200, mixed.text)
        self.assertTrue(mixed.json()["report"]["ok"], mixed.json()["report"].get("errors"))
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-a", "org-b"])
        self.assertEqual(
            [org["org_id"] for org in mixed.json()["impact"]["organizations"]],
            ["org-a"],
            "影响面展示保持原有组织不变",
        )

        # 独立团队：解析不到组织，affected_orgs 保持空列表（scope 空串）。
        independent = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-free", "user_id": "u-member-b", "role": "user", "enabled": True}],
            reason="独立团队成员变更",
        )
        self.assertEqual(independent.status_code, 200, independent.text)
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), [])

        # 影响面不可用时仍写入已解析的团队组织（避免丢失成员变更审计范围）。
        unavailable_impact = {
            "model_groups": [],
            "window_days": main.IMPACT_WINDOW_DAYS,
            "available": False,
            "reason": "usage_db_not_configured",
            "organizations": [],
            "keys": 0,
            "calls": 0,
            **main.timezone_fields(main._usage_offset_minutes()),
        }
        with mock.patch.object(main, "_estimate_impact", return_value=unavailable_impact):
            unavailable = await self._plan(
                [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
                reason="影响面不可用但成员变更",
            )
        self.assertEqual(unavailable.status_code, 200, unavailable.text)
        self.assertFalse(unavailable.json()["impact"]["available"])
        self.assertEqual(
            self._calls()[-1]["doc"].get("affected_orgs"),
            ["org-a"],
            "影响面不可用时成员变更仍需写入已解析团队组织",
        )

        # 身份库不可读：解析不到组织，失败关闭为空，不影响计划生成。
        broken = self.root / "not-a-db-dir"
        broken.mkdir()
        with mock.patch.object(main, "KEYS_DB", str(broken)):
            unreadable = await self._plan(
                [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
                reason="身份库不可读",
            )
        self.assertEqual(unreadable.status_code, 200, unreadable.text)
        self.assertIn(self._calls()[-1]["doc"].get("affected_orgs"), (None, []), "身份库不可读时 scope 保持空")
