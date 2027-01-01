"""议题 #484：团队生命周期、模型上限与停用失败关闭（管理面链路、审计可见范围与权限边界）。

对应 docs/test/484-团队生命周期模型上限与停用失败关闭.md（AC-1 至 AC-5）。只改测试与夹具，不改产品运行代码；
夹具中的密钥哈希/前缀/口令均为明显测试哨兵（SENTINEL-*），不读本机口令或 .local 文件。

- 管理面 `/api/change/plan` → 预览确认 → `/api/change/apply` 链路用 GATEWAY_BIN 测试桩按网关
  `admin apply` 子进程契约模拟 `team.*` 写操作与审计落库（真实网关的停用组织校验、删除引用清单、
  改前快照、旧库失败关闭与数据面失败关闭由 Rust 用例守卫：`gateway/src/admin_apply/tests/team_lifecycle_484_tests.rs`
  与 `gateway/tests/team_lifecycle_484.rs`）。
- AC-1：绑定组织管理员新建/编辑团队写范围（只能挂本组织，编辑不得置空或改挂外部组织，403 可读原因、零变化）；
  平台超管不受限；不存在的模型被拒且原上限不变；缺必填项被拒；`team.disable/enable/delete` 与团队成员不变。
- AC-2：团队模型上限字段在团队列表/详情/内嵌清单的读取展示（设置/保留/清空后的数组与空值语义），
  不存在模型在预览拒绝；真实数据面交集由 Rust 端到端用例覆盖。
- AC-3：停用/启用后团队目录、详情、内嵌成员/项目/密钥计数与清单保留，状态正确；真实数据面立即失败关闭与恢复
  由 Rust 端到端用例覆盖。
- AC-4：删除成功后目录消失、详情与直接访问返回 404 `team_not_found`、不误伤其他团队；成功删除审计快照
  经 `/api/changes` 透传（独立团队 `organization_id` 显式 `null`）；旧审计行无 `snapshot` 保持旧形状；
  真实引用一次列全与快照写入由 Rust 用例守卫。
- AC-5：四类团队生命周期操作（upsert/disable/enable/delete）的 `affected_orgs`→`admin_changes.scope`
  覆盖迁移并集、独立团队空、绑定组织管理员 `/api/changes` 与团队时间线可见、平台超管可见、团队管理员
  （org_member）无变更来源、影响面不可用仍写入、解析不到组织保持空、旧行兼容；二次验证取消/缺少/错误/
  过期/重复使用零变化与正确通过；角色范围、无 ChatUI 与权限矩阵不变。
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

PASSWORD = "StrongPassw0rd!484"
WRONG_PASSWORD = "StrongPassw0rd!484-wrong"
HASH_SENTINELS = (
    "SENTINEL-HASH-484-TM-A-1",
    "SENTINEL-HASH-484-TM-A-SA",
    "SENTINEL-HASH-484-TM-B",
)
PREFIX_SENTINELS = (
    "SENTINEL-PREFIX-484-TM-A-1",
    "SENTINEL-PREFIX-484-TM-A-SA",
    "SENTINEL-PREFIX-484-TM-B",
)

STUB_TEMPLATE = r'''#!/usr/bin/env python3
"""#484 测试桩：按网关 admin apply 子进程契约模拟团队生命周期操作与审计。"""
import json
import sqlite3
import sys
from datetime import datetime, timezone

CONFIG_PATH = __CONFIG_PATH__


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_models(raw):
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, list) else None


def team_row(conn, tid):
    row = conn.execute(
        "SELECT id, tenant_id, organization_id, name, team_alias, description, models, enabled "
        "FROM teams WHERE id = ?",
        (tid,),
    ).fetchone()
    if row is None:
        return None
    data = {"id": row["id"], "tenant_id": row["tenant_id"]}
    for key in ("organization_id", "name", "team_alias", "description"):
        if row[key] is not None:
            data[key] = row[key]
    models = parse_models(row["models"])
    if models is not None:
        data["models"] = models
    data["enabled"] = bool(row["enabled"])
    return data


def team_after(op, before):
    data = {"id": str(op.get("id") or ""), "tenant_id": op.get("tenant_id") or "t1"}
    for key in ("organization_id", "name", "team_alias", "description"):
        if op.get(key) is not None:
            data[key] = op[key]
    if "models" in op and op.get("models") is not None:
        data["models"] = list(op["models"])
    elif before and "models" in before:
        data["models"] = before["models"]
    data["enabled"] = bool(op.get("enabled", True))
    return data


def build_plan(conn, doc):
    changes = []
    errors = []
    for op in doc.get("ops") or []:
        if not isinstance(op, dict):
            errors.append("操作必须是对象")
            continue
        name = str(op.get("op") or "")
        if name == "team.upsert":
            tid = str(op.get("id") or "")
            before = team_row(conn, tid)
            if before is not None and str(before["tenant_id"]) != str(op.get("tenant_id") or "t1"):
                errors.append("团队所属租户建好后不可修改：" + tid)
            if not tid:
                errors.append("团队编号必填")
            changes.append(
                {"op": "team.upsert", "id": tid, "before": before, "after": team_after(op, before)}
            )
        elif name in ("team.disable", "team.enable"):
            tid = str(op.get("id") or "")
            before = team_row(conn, tid)
            if before is None:
                errors.append("团队不存在：" + tid)
                after = None
            else:
                after = dict(before)
                after["enabled"] = name == "team.enable"
            changes.append({"op": name, "id": tid, "before": before, "after": after})
        elif name == "team.delete":
            tid = str(op.get("id") or "")
            before = team_row(conn, tid)
            if before is None:
                errors.append("团队不存在：" + tid)
            changes.append({"op": "team.delete", "id": tid, "before": before, "after": None})
        elif name == "team.member.upsert":
            tid = str(op.get("team_id") or "")
            uid = str(op.get("user_id") or "")
            row = conn.execute(
                "SELECT team_id, user_id, role, enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
                (tid, uid),
            ).fetchone()
            before = None
            if row is not None:
                before = {"team_id": row["team_id"], "user_id": row["user_id"],
                          "role": row["role"], "enabled": bool(row["enabled"])}
            after = {"team_id": tid, "user_id": uid, "role": str(op.get("role") or "user"),
                     "enabled": bool(op.get("enabled", True))}
            changes.append({"op": name, "id": uid + "@" + tid, "before": before, "after": after})
        elif name == "team.member.remove":
            tid = str(op.get("team_id") or "")
            uid = str(op.get("user_id") or "")
            row = conn.execute(
                "SELECT team_id, user_id, role, enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
                (tid, uid),
            ).fetchone()
            before = None
            if row is not None:
                before = {"team_id": row["team_id"], "user_id": row["user_id"],
                          "role": row["role"], "enabled": bool(row["enabled"])}
            if before is None:
                errors.append("团队成员关系不存在：" + uid + "@" + tid)
            changes.append({"op": name, "id": uid + "@" + tid, "before": before, "after": None})
        else:
            errors.append("测试桩不支持的操作：" + name)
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


def execute_ops(conn, ops):
    for op in ops:
        if not isinstance(op, dict):
            continue
        name = op.get("op")
        if name == "team.upsert":
            tid = str(op.get("id") or "")
            exists = conn.execute("SELECT 1 FROM teams WHERE id = ?", (tid,)).fetchone()
            models = op.get("models")
            models_text = json.dumps(list(models), ensure_ascii=False) if isinstance(models, list) else None
            if exists:
                if "models" in op and isinstance(models, list):
                    conn.execute(
                        "UPDATE teams SET organization_id = ?, name = ?, team_alias = ?, description = ?, "
                        "models = ?, enabled = ? WHERE id = ?",
                        (op.get("organization_id") or None, op.get("name") or None,
                         op.get("team_alias") or None, op.get("description") or None,
                         models_text, 1 if bool(op.get("enabled", True)) else 0, tid),
                    )
                else:
                    conn.execute(
                        "UPDATE teams SET organization_id = ?, name = ?, team_alias = ?, description = ?, "
                        "enabled = ? WHERE id = ?",
                        (op.get("organization_id") or None, op.get("name") or None,
                         op.get("team_alias") or None, op.get("description") or None,
                         1 if bool(op.get("enabled", True)) else 0, tid),
                    )
            else:
                conn.execute(
                    "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (tid, op.get("tenant_id") or "t1", op.get("organization_id") or None,
                     op.get("name") or None, op.get("team_alias") or None,
                     op.get("description") or None, models_text,
                     1 if bool(op.get("enabled", True)) else 0),
                )
        elif name == "team.disable":
            conn.execute("UPDATE teams SET enabled = 0 WHERE id = ?", (str(op.get("id") or ""),))
        elif name == "team.enable":
            conn.execute("UPDATE teams SET enabled = 1 WHERE id = ?", (str(op.get("id") or ""),))
        elif name == "team.delete":
            tid = str(op.get("id") or "")
            conn.execute("DELETE FROM team_memberships WHERE team_id = ?", (tid,))
            conn.execute("DELETE FROM teams WHERE id = ?", (tid,))
        elif name == "team.member.upsert":
            conn.execute(
                "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?) "
                "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
                (str(op.get("team_id") or ""), str(op.get("user_id") or ""),
                 str(op.get("role") or "user"), 1 if bool(op.get("enabled", True)) else 0),
            )
        elif name == "team.member.remove":
            conn.execute(
                "DELETE FROM team_memberships WHERE team_id = ? AND user_id = ?",
                (str(op.get("team_id") or ""), str(op.get("user_id") or "")),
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
            scope = ",".join(str(org) for org in (doc.get("affected_orgs") or []))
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


def audit_changes_json(changes):
    entries = []
    for change in changes:
        before = change.get("before")
        after = change.get("after")
        diff = {}
        if before is None and isinstance(after, dict):
            for key, value in after.items():
                if value is not None:
                    diff[key] = [None, value]
        elif isinstance(before, dict) and after is None:
            if "enabled" in before:
                diff["enabled"] = [before.get("enabled"), False]
        elif isinstance(before, dict) and isinstance(after, dict):
            for key in sorted(set(before) | set(after)):
                old = before.get(key)
                new = after.get(key)
                if old != new:
                    diff[key] = [old, new]
        entry = {"op": change["op"], "id": change["id"], "diff": diff}
        if change["op"] == "team.delete" and isinstance(before, dict):
            entry["snapshot"] = {
                "id": before.get("id"),
                "organization_id": before.get("organization_id"),
                "name": before.get("name"),
                "team_alias": before.get("team_alias"),
                "description": before.get("description"),
                "models": before.get("models"),
                "enabled": before.get("enabled"),
            }
        entries.append(entry)
    return json.dumps(entries, ensure_ascii=False)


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
        if keys:
            conn = sqlite3.connect(keys)
            conn.row_factory = sqlite3.Row
            report = build_plan(conn, doc)
        else:
            report = {"ok": False, "errors": ["测试桩缺少 --keys"], "changes": [],
                      "reload_required": False, "exit_code": 2}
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
        fail_id = config.get("fail_apply_team")
        if fail_id and any(
            isinstance(op, dict) and op.get("op") == "team.delete" and str(op.get("id") or "") == fail_id
            for op in doc.get("ops") or []
        ):
            insert_audit(registry, change_id, doc, "rejected", "[]")
            report["ok"] = False
            report["errors"] = ["模拟并发冲突：团队在预览后被修改，请重新预览"]
            report["mode"] = "apply"
            report["exit_code"] = 2
            sys.stdout.write(json.dumps(report, ensure_ascii=False))
            return 2
        execute_ops(conn, doc.get("ops") or [])
        if conn is not None:
            conn.commit()
        insert_audit(registry, change_id, doc, "applied", audit_changes_json(report["changes"]))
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
            enabled INTEGER NOT NULL, key_prefix TEXT, expires_at TEXT, created_at TEXT,
            note TEXT, allowed_models TEXT, key_alias TEXT, blocked INTEGER NOT NULL DEFAULT 0,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部');
        INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部组织');
        INSERT INTO organizations VALUES ('org-c','t1','external',1,'第三组织');
        INSERT INTO organizations VALUES ('org-off','t1','external',0,'停用组织');
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-a','t1','org-a','团队 A','ta','A 团队','["m-alpha"]',1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,'["m-beta"]',1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-free','t1',NULL,'独立团队',NULL,NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-off','t1','org-off','停用组织团队',NULL,NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-migrate','t1','org-a','迁移团队',NULL,NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-del-a','t1','org-a','待删团队 A','da','待删除团队','["m-alpha"]',1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-del-b','t1','org-b','待删团队 B',NULL,NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-del-free','t1',NULL,'待删独立团队',NULL,NULL,NULL,1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, models, enabled)
            VALUES ('tm-del-fail','t1','org-a','失败演练团队',NULL,NULL,NULL,1);
        INSERT INTO users VALUES ('u-member-a','t1','internal','member-a','成员 A','成员 A',1,'active');
        INSERT INTO users VALUES ('u-member-b','t1','internal','member-b','成员 B','成员 B',1,'active');
        INSERT INTO users VALUES ('u-other-org','t1','internal','other-org','其他组织','其他组织',1,'active');
        INSERT INTO users VALUES ('acct-teama','t1','external','teamadmin-a','团队管理员账号','团队管理员账号',1,'active');
        INSERT INTO users VALUES ('acct-member','t1','external','member-a-act','普通成员账号','普通成员账号',1,'active');
        INSERT INTO organization_memberships VALUES ('u-member-a','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-member-b','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-other-org','org-b','org_member',1);
        INSERT INTO organization_memberships VALUES ('acct-orgadmin-a','org-a','org_admin',1);
        INSERT INTO organization_memberships VALUES ('acct-orgadmin-b','org-b','org_admin',1);
        INSERT INTO organization_memberships VALUES ('acct-orgadmin-c','org-c','org_admin',1);
        INSERT INTO organization_memberships VALUES ('acct-teama','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acct-member','org-a','org_member',1);
        INSERT INTO organization_memberships VALUES ('acct-intmember','org-a','org_member',1);
        INSERT INTO team_memberships VALUES ('tm-a','acct-teama','admin',1);
        INSERT INTO team_memberships VALUES ('tm-a','acct-member','user',1);
        INSERT INTO team_memberships VALUES ('tm-a','u-member-a','user',1);
        INSERT INTO team_memberships VALUES ('tm-a2','u-member-a','user',1);
        INSERT INTO projects VALUES ('p-a-1','t1','tm-a',NULL,'项目 A1',NULL,NULL,1);
        INSERT INTO projects VALUES ('p-a2-1','t1','tm-a2',NULL,'项目 A2',NULL,NULL,1);
        INSERT INTO virtual_keys
            (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, key_alias, is_service_account)
            VALUES ('k-a-1','t1','SENTINEL-HASH-484-TM-A-1',1,'SENTINEL-PREFIX-484-TM-A-1','u-member-a','org-a','tm-a','团队密钥一',0);
        INSERT INTO virtual_keys
            (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, key_alias, is_service_account)
            VALUES ('k-a-sa','t1','SENTINEL-HASH-484-TM-A-SA',1,'SENTINEL-PREFIX-484-TM-A-SA',NULL,'org-a','tm-a',NULL,1);
        INSERT INTO virtual_keys
            (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, key_alias, is_service_account)
            VALUES ('k-b-1','t1','SENTINEL-HASH-484-TM-B',1,'SENTINEL-PREFIX-484-TM-B','u-other-org','org-b','tm-b',NULL,0);
        """
    )
    conn.commit()
    conn.close()


class TeamLifecycle484Tests(unittest.IsolatedAsyncioTestCase):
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
            account, invite = self.store.create_account(
                login, kind, login, created_by="bootstrap", account_id=account_id
            )
            self.store.accept_invite(invite["token"], PASSWORD)
            if role:
                self.perm.set_role(account["id"], role, updated_by="test")
            return account["id"]

        self.root_id = add_account("root484", "internal", "platform_admin", account_id="acct-root484")
        add_account("orgadmin-a", "external", account_id="acct-orgadmin-a")
        add_account("orgadmin-b", "external", account_id="acct-orgadmin-b")
        add_account("orgadmin-c", "external", account_id="acct-orgadmin-c")
        add_account("teamadmin-a", "external", account_id="acct-teama")
        add_account("member-a", "external", account_id="acct-member")
        add_account("readonly484", "internal", "internal_readonly", account_id="acct-readonly")
        add_account("ops484", "internal", "ops", account_id="acct-ops")
        add_account("cost484", "internal", "cost_admin", account_id="acct-cost")
        add_account("intmember484", "internal", "internal_member", account_id="acct-intmember")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER
            );
            INSERT INTO endpoints VALUES ('e-alpha','p1','m-alpha',1);
            INSERT INTO endpoints VALUES ('e-beta','p1','m-beta',1);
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

        self.config_path.write_text(
            json.dumps({"calls": str(self.calls_path)}), encoding="utf-8"
        )
        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.config_path))),
            encoding="utf-8",
        )
        self.stub_path.chmod(0o755)

        self.session_ctx = self._ctx(self.root_id, "root484", "internal")
        self.plans: dict = {}
        self.reload_calls = 0

        async def fake_gateway_reload():
            self.reload_calls += 1
            return {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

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
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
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
        if stored in (
            "platform_admin", "ops", "cost_admin", "internal_readonly", "machine", "internal_member",
        ):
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
            "session_id": "sess-484-" + login,
        }

    def _use(self, account_id: str, login: str, kind: str = "external") -> None:
        self.session_ctx = self._ctx(account_id, login, kind)

    def _use_root(self) -> None:
        self.session_ctx = self._ctx(self.root_id, "root484", "internal")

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
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "admin_changes" not in tables:
                return []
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

    def _state_snapshot(self) -> dict:
        return {
            "teams": self._keys_rows(
                "SELECT id, organization_id, name, team_alias, description, models, enabled FROM teams ORDER BY id"
            ),
            "team_memberships": self._keys_rows(
                "SELECT team_id, user_id, role, enabled FROM team_memberships ORDER BY team_id, user_id"
            ),
            "projects": self._keys_rows(
                "SELECT id, team_id, name, enabled FROM projects ORDER BY id"
            ),
            "keys": self._keys_rows(
                "SELECT id, enabled, team_id, is_service_account FROM virtual_keys ORDER BY id"
            ),
            "audit_count": len(self._audit_rows()),
        }

    def _assert_no_sensitive(self, text: str) -> None:
        for sentinel in HASH_SENTINELS + PREFIX_SENTINELS + (PASSWORD, WRONG_PASSWORD, "sk-sentinel-484"):
            self.assertNotIn(sentinel, text, "响应/审计不得出现密钥哈希、前缀或口令哨兵")

    def _slow_fail_flag(self, team_id: str | None) -> None:
        payload = {"calls": str(self.calls_path)}
        if team_id is not None:
            payload["fail_apply_team"] = team_id
        self.config_path.write_text(json.dumps(payload), encoding="utf-8")

    async def _plan(self, ops: list[dict], *, reason: str = "测试变更", form: dict | None = None):
        payload: dict = {"ops": ops, "reason": reason}
        if form is not None:
            payload["form"] = form
        return await self.client.post("/api/change/plan", json=payload)

    async def _apply(self, token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    async def _reauth(self, token: str, password: str = PASSWORD):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": password}
        )

    async def _plan_and_apply(
        self, ops: list[dict], *, reason: str = "测试变更", form: dict | None = None, reauth: bool = False
    ):
        planned = await self._plan(ops, reason=reason, form=form)
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body["report"].get("errors"))
        token = body.get("change_token")
        self.assertTrue(token, body)
        proof = None
        if body.get("reauth", {}).get("required") or reauth:
            issued = await self._reauth(token, PASSWORD)
            self.assertEqual(issued.status_code, 200, issued.text)
            proof = issued.json()["reauth_token"]
        applied = await self._apply(token, proof)
        return planned, applied, token, proof

    async def _proof_for(self, token: str) -> str:
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        return issued.json()["reauth_token"]

    def _changes_by_id(self, body: dict) -> dict[str, dict]:
        return {row["change_id"]: row for row in body.get("changes", [])}

    def _add_cross_scope_project_and_key(self) -> None:
        """最小夹具：org-a 可见团队 tm-a 下的密钥指向 org-b 的项目 p-b-1（跨范围项目标识）。

        只在单个用例内插入，不改共享夹具的既有计数断言；密钥哈希/前缀为明显哨兵。
        """
        self._exec_keys(
            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, models, enabled) "
            "VALUES ('p-b-1','t1','tm-b','pb-1','项目 B1',NULL,NULL,1)"
        )
        self._exec_keys(
            "INSERT INTO virtual_keys "
            "(id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, project_id, is_service_account) "
            "VALUES ('k-a-cross-proj','t1','SENTINEL-HASH-484-CROSS-PROJ',1,'SENTINEL-PREFIX-484-CROSS-PROJ',"
            "NULL,'org-a','tm-a','p-b-1',0)"
        )

    # ── AC-1：团队新建/编辑、写范围收紧与字段校验 ─────────────────────────────

    async def test_ac1_org_admin_team_upsert_scope_fields_and_boundaries(self):
        self._use("acct-orgadmin-a", "orgadmin-a")

        # 本组织新建与编辑：字段写入并在团队列表/详情一致。
        _, applied, _, _ = await self._plan_and_apply(
            [{
                "op": "team.upsert", "id": "tm-new-a", "organization_id": "org-a",
                "name": "新建团队 A", "team_alias": "new-a", "description": "新建简介",
                "models": ["m-beta"], "enabled": True,
            }],
            reason="组织管理员新建本组织团队",
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        detail = await self.client.get("/api/teams/tm-new-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        team = detail.json()["team"]
        self.assertEqual(team["organization_id"], "org-a")
        self.assertEqual(team["name"], "新建团队 A")
        self.assertEqual(team["team_alias"], "new-a")
        self.assertEqual(team["description"], "新建简介")
        self.assertEqual(team["models"], ["m-beta"])
        self.assertTrue(team["enabled"])
        rows = {row["id"]: row for row in (await self.client.get("/api/teams")).json()["teams"]}
        self.assertEqual(rows["tm-new-a"]["organization_id"], "org-a")
        self.assertEqual(rows["tm-new-a"]["models"], ["m-beta"])
        self.assertEqual(rows["tm-new-a"]["member_count"], 0)
        self.assertEqual(rows["tm-new-a"]["project_count"], 0)
        self.assertEqual(rows["tm-new-a"]["key_count"], 0)

        # 编辑既有团队保持原组织：只改字段，不传 models 时保留原上限。
        calls_before = len(self._calls())
        _, edited, _, _ = await self._plan_and_apply(
            [{
                "op": "team.upsert", "id": "tm-a", "organization_id": "org-a",
                "name": "团队 A 改", "team_alias": "ta2", "description": "改后简介", "enabled": True,
            }],
            reason="组织管理员编辑本组织团队",
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        team = (await self.client.get("/api/teams/tm-a")).json()["team"]
        self.assertEqual((team["name"], team["team_alias"], team["description"]), ("团队 A 改", "ta2", "改后简介"))
        self.assertEqual(team["models"], ["m-alpha"], "未提交 models 保留原模型上限")

        # 预览取消零变化。
        cancel_snapshot = self._state_snapshot()
        preview = await self._plan(
            [{"op": "team.upsert", "id": "tm-a", "organization_id": "org-a", "name": "取消改名", "enabled": True}],
            reason="预览后取消",
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(self._state_snapshot(), cancel_snapshot, "预览取消零变化")

        # 确认②：不得把团队移出所属组织（置空/不传 organization_id/外部组织）或新建独立/外部组织团队。
        calls_before = len(self._calls())
        denied_cases = [
            {"op": "team.upsert", "id": "tm-a", "organization_id": None, "name": "改成独立", "enabled": True},
            {"op": "team.upsert", "id": "tm-a", "name": "不传组织", "enabled": True},
            {"op": "team.upsert", "id": "tm-a", "organization_id": "org-b", "name": "改挂外部", "enabled": True},
            {"op": "team.upsert", "id": "tm-new-b", "organization_id": "org-b", "name": "外部新团队", "enabled": True},
            {"op": "team.upsert", "id": "tm-new-free", "organization_id": None, "name": "独立新团队", "enabled": True},
            {"op": "team.upsert", "id": "tm-new-off", "organization_id": "org-off", "name": "停用组织新团队", "enabled": True},
        ]
        for op in denied_cases:
            with self.subTest(op=op):
                resp = await self._plan([op], reason="绑定组织管理员越界团队写")
                self.assertEqual(resp.status_code, 403, resp.text)
                body = resp.json()
                self.assertEqual(body.get("error"), "forbidden")
                self.assertEqual(body.get("reason"), "out_of_scope")
                self.assertIn("所属组织", body.get("message", ""), "拒绝原因可读且不泄露存在性")
                self.assertNotIn("org-b", body.get("message", ""), "错误文案不泄露目标组织存在性")
        # 精确核对零变化：拒绝请求不改数据、不新增审计、不调用网关。
        state_after_rejects = self._state_snapshot()
        self.assertEqual(len(self._calls()), calls_before, "范围拒绝不调用网关")
        self.assertEqual(state_after_rejects["teams"], [
            row for row in state_after_rejects["teams"] if row[0] not in ("tm-new-b", "tm-new-free", "tm-new-off")
        ], "拒绝的新建团队未落库")
        self.assertNotIn("tm-new-b", [row[0] for row in state_after_rejects["teams"]])
        self.assertNotIn("tm-new-free", [row[0] for row in state_after_rejects["teams"]])
        tm_a_row = next(row for row in state_after_rejects["teams"] if row[0] == "tm-a")
        self.assertEqual(tm_a_row[1], "org-a", "团队归属未被改动")
        self.assertEqual(tm_a_row[4], "改后简介")

        # team.disable / team.enable / team.delete 与团队成员操作不受新建/编辑范围收紧影响。
        _, disabled, _, _ = await self._plan_and_apply(
            [{"op": "team.disable", "id": "tm-a2"}], reason="组织管理员停用本组织团队"
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(
            self._keys_rows("SELECT enabled FROM teams WHERE id='tm-a2'"), [(0,)]
        )
        _, enabled, _, _ = await self._plan_and_apply(
            [{"op": "team.enable", "id": "tm-a2"}], reason="组织管理员启用本组织团队"
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertEqual(
            self._keys_rows("SELECT enabled FROM teams WHERE id='tm-a2'"), [(1,)]
        )
        _, member_ok, _, _ = await self._plan_and_apply(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
            reason="组织管理员维护团队成员",
        )
        self.assertEqual(member_ok.status_code, 200, member_ok.text)
        self.assertIn(("tm-a", "u-member-b", "user", 1), self._keys_rows(
            "SELECT team_id, user_id, role, enabled FROM team_memberships WHERE team_id='tm-a'"
        ))
        _, deleted, _, _ = await self._plan_and_apply(
            [{"op": "team.delete", "id": "tm-del-a"}], reason="组织管理员删除本组织团队", reauth=True
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self._keys_rows("SELECT 1 FROM teams WHERE id='tm-del-a'"), [])

        # 平台超管不受限：独立团队、外部组织团队与把既有团队改为独立都可以。
        self._use_root()
        _, free_ok, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-root-free", "organization_id": None, "name": "超管独立团队", "enabled": True}],
            reason="平台超管新建独立团队",
        )
        self.assertEqual(free_ok.status_code, 200, free_ok.text)
        _, b_ok, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-root-b", "organization_id": "org-b", "name": "超管组织 B", "enabled": True}],
            reason="平台超管新建组织 B 团队",
        )
        self.assertEqual(b_ok.status_code, 200, b_ok.text)
        _, detach_ok, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-b", "organization_id": None, "name": "超管改独立", "enabled": True}],
            reason="平台超管把组织 B 团队改为独立",
        )
        self.assertEqual(detach_ok.status_code, 200, detach_ok.text)
        self.assertEqual(
            self._keys_rows("SELECT organization_id FROM teams WHERE id='tm-b'"), [(None,)]
        )

        # 缺必填项：表单完整校验与计划路径都拒绝并说明。
        self._use("acct-orgadmin-a", "orgadmin-a")
        form_denied = await self._plan(
            [{"op": "team.upsert", "organization_id": "org-a", "name": "缺编号"}],
            reason="缺团队编号",
            form={"kind": "team_upsert", "values": {"organization_id": "org-a", "name": "缺编号"}},
        )
        self.assertEqual(form_denied.status_code, 422, form_denied.text)
        self.assertEqual(form_denied.json()["error"], "form_validation_failed")
        self.assertTrue(
            any(item.get("field") == "id" and "必填" in item.get("message", "") for item in form_denied.json()["errors"]),
            form_denied.json(),
        )
        validate_denied = await self.client.post(
            "/api/forms/validate", json={"kind": "team_upsert", "values": {"name": "缺编号"}}
        )
        self.assertEqual(validate_denied.status_code, 422, validate_denied.text)
        self.assertEqual(validate_denied.json()["error"], "form_validation_failed")
        self._assert_no_sensitive(
            json.dumps(self._audit_rows(), ensure_ascii=False)
            + json.dumps((await self.client.get("/api/changes?limit=200")).json(), ensure_ascii=False)
        )

    async def test_ac1_ac2_invalid_model_rejected_before_write_and_limit_unchanged(self):
        self._use_root()
        before = self._state_snapshot()
        calls_before = len(self._calls())
        denied = await self._plan(
            [{
                "op": "team.upsert", "id": "tm-a", "organization_id": "org-a",
                "name": "团队 A", "models": ["m-missing"], "enabled": True,
            }],
            reason="团队模型不存在",
        )
        self.assertEqual(denied.status_code, 422, denied.text)
        body = denied.json()
        self.assertEqual(body["error"], "change_document_rejected")
        self.assertIn("可用模型不存在：m-missing", body.get("detail", ""))
        self.assertEqual(self._state_snapshot(), before, "不存在的模型零变化")
        self.assertEqual(len(self._calls()), calls_before, "跨库校验拒绝不调用网关")
        self.assertEqual(
            self._keys_rows("SELECT models FROM teams WHERE id='tm-a'"), [('["m-alpha"]',)]
        )

        # 合法模型通过预览但取消后零变化（原上限不变）。
        planned = await self._plan(
            [{
                "op": "team.upsert", "id": "tm-a", "organization_id": "org-a",
                "name": "团队 A", "models": ["m-alpha", "m-beta"], "enabled": True,
            }],
            reason="合法模型预览后取消",
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        self.assertTrue(planned.json()["report"]["ok"], planned.json()["report"].get("errors"))
        self.assertEqual(self._state_snapshot(), before, "预览取消零变化")
        self.assertEqual(
            self._keys_rows("SELECT models FROM teams WHERE id='tm-a'"), [('["m-alpha"]',)]
        )

    # ── AC-2 / AC-3：模型队列与停用状态的读取面（真实数据面由 Rust 用例覆盖） ──

    async def test_ac2_ac3_team_model_fields_and_disable_preserves_refs_on_read_surfaces(self):
        self._use_root()
        detail = await self.client.get("/api/teams/tm-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        data = detail.json()
        self.assertEqual(data["team"]["models"], ["m-alpha"])
        self.assertTrue(data["team"]["enabled"])
        self.assertEqual(len(data["members"]), 3)
        self.assertEqual(len(data["projects"]), 1)
        self.assertEqual({key["id"] for key in data["keys"]}, {"k-a-1", "k-a-sa"})
        self.assertTrue(all("key_hash" not in key for key in data["keys"]), "内嵌密钥返回不含哈希")
        self.assertEqual(
            {key["id"]: key["is_service_account"] for key in data["keys"]},
            {"k-a-1": False, "k-a-sa": True},
        )
        listed = {row["id"]: row for row in (await self.client.get("/api/teams")).json()["teams"]}
        self.assertEqual(listed["tm-a"]["member_count"], len(data["members"]))
        self.assertEqual(listed["tm-a"]["project_count"], len(data["projects"]))
        self.assertEqual(listed["tm-a"]["key_count"], len(data["keys"]))

        # 模型上限读取：未设置/空列表/名单三种值分别还原为 None / [] / 数组。
        self._exec_keys("UPDATE teams SET models = NULL WHERE id = 'tm-a'")
        self.assertIsNone((await self.client.get("/api/teams/tm-a")).json()["team"]["models"])
        self._exec_keys("UPDATE teams SET models = '[]' WHERE id = 'tm-a'")
        self.assertEqual((await self.client.get("/api/teams/tm-a")).json()["team"]["models"], [])
        listed = {row["id"]: row for row in (await self.client.get("/api/teams")).json()["teams"]}
        self.assertEqual(listed["tm-a"]["models"], [])
        self._exec_keys("UPDATE teams SET models = '[\"m-alpha\",\"m-beta\"]' WHERE id = 'tm-a'")
        self.assertEqual(
            (await self.client.get("/api/teams/tm-a")).json()["team"]["models"], ["m-alpha", "m-beta"]
        )

        # 停用：不改成员/项目/密钥引用，团队目录与详情显示停用；启用恢复。
        _, disabled, _, _ = await self._plan_and_apply(
            [{"op": "team.disable", "id": "tm-a"}], reason="停用团队读取面"
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(self.reload_calls, 0, "身份库改动不触发重载")
        detail = (await self.client.get("/api/teams/tm-a")).json()
        self.assertFalse(detail["team"]["enabled"])
        self.assertEqual(len(detail["members"]), 3, "停用不删成员")
        self.assertEqual(len(detail["projects"]), 1, "停用不删项目引用")
        self.assertEqual({key["id"] for key in detail["keys"]}, {"k-a-1", "k-a-sa"}, "停用不删密钥引用")
        listed = {row["id"]: row for row in (await self.client.get("/api/teams")).json()["teams"]}
        self.assertFalse(listed["tm-a"]["enabled"])
        self.assertEqual(listed["tm-a"]["member_count"], 3)
        self.assertEqual(listed["tm-a"]["project_count"], 1)
        self.assertEqual(listed["tm-a"]["key_count"], 2)

        _, enabled, _, _ = await self._plan_and_apply(
            [{"op": "team.enable", "id": "tm-a"}], reason="启用团队读取面"
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue((await self.client.get("/api/teams/tm-a")).json()["team"]["enabled"])
        self.assertEqual(self.reload_calls, 0)

    # ── 可见行内跨范围归属标识/来源字段：可见性与计数、脱敏口径、平台超管原始 ──

    async def test_ac2_ac3_team_directory_and_detail_visibility_counts_and_superadmin_raw(self):
        def team_rows(body: dict) -> dict[str, dict]:
            return {row["id"]: row for row in body["teams"]}

        # 平台超管保持原始展示：全部团队、组织编号（含独立团队空值）与原始计数。
        self._use_root()
        root_teams = team_rows((await self.client.get("/api/teams")).json())
        self.assertIn("tm-b", root_teams, "平台超管可见外部组织团队")
        self.assertEqual(root_teams["tm-b"]["organization_id"], "org-b")
        self.assertIsNone(root_teams["tm-free"]["organization_id"], "独立团队 organization_id 为空")
        self.assertEqual(root_teams["tm-off"]["organization_id"], "org-off")
        self.assertEqual(root_teams["tm-a"]["key_count"], 2)
        root_detail = (await self.client.get("/api/teams/tm-a")).json()
        self.assertEqual(root_detail["team"]["organization_id"], "org-a")
        self.assertEqual(
            (len(root_detail["members"]), len(root_detail["projects"]), len(root_detail["keys"])),
            (3, 1, 2),
        )
        root_tm_b = (await self.client.get("/api/teams/tm-b")).json()
        self.assertEqual(root_tm_b["team"]["organization_id"], "org-b")
        self.assertEqual({key["id"] for key in root_tm_b["keys"]}, {"k-b-1"})
        root_b_key = root_tm_b["keys"][0]
        self.assertEqual(root_b_key["team_id"], "tm-b", "平台超管保持原始团队标识")
        self.assertEqual(root_b_key["organization_id"], "org-b", "平台超管保持原始组织标识")

        # 绑定组织管理员 A：只看到本组织团队，行内归属与可见范围一致，计数与平台超管相同。
        self._use("acct-orgadmin-a", "orgadmin-a")
        teams_a = team_rows((await self.client.get("/api/teams")).json())
        self.assertEqual(set(teams_a), {"tm-a", "tm-a2", "tm-migrate", "tm-del-a", "tm-del-fail"})
        self.assertEqual({row["organization_id"] for row in teams_a.values()}, {"org-a"})
        for field in ("member_count", "project_count", "key_count"):
            self.assertEqual(teams_a["tm-a"][field], root_teams["tm-a"][field], field + " 不受隐藏影响")
        list_text = json.dumps(teams_a, ensure_ascii=False)
        for hidden in (
            "org-b", "org-off", "tm-b", "tm-del-b", "tm-free", "tm-del-free", "tm-off",
            "k-b-1", "u-other-org", "外部组织", "停用组织团队",
        ):
            self.assertNotIn(hidden, list_text, "受限角色团队列表不展示范围外可识别标识：" + hidden)
        detail_a = (await self.client.get("/api/teams/tm-a")).json()
        self.assertEqual(detail_a["team"]["organization_id"], "org-a")
        self.assertEqual(
            (len(detail_a["members"]), len(detail_a["projects"]), len(detail_a["keys"])),
            (3, 1, 2),
        )
        self.assertEqual({key["id"] for key in detail_a["keys"]}, {"k-a-1", "k-a-sa"})
        for key in detail_a["keys"]:
            self.assertEqual(key["team_id"], "tm-a", "本组织可见团队标识保留")
            self.assertEqual(key["organization_id"], "org-a")
        detail_text = json.dumps(detail_a, ensure_ascii=False)
        for hidden in ("org-b", "org-off", "tm-b", "tm-free", "k-b-1", "u-other-org", "p-b-1", "项目 B1"):
            self.assertNotIn(hidden, detail_text, "受限角色团队详情不展示范围外可识别标识：" + hidden)
        # 跨组织、独立、停用组织与不存在团队统一 404，不泄露隐藏团队存在性。
        ghost = await self.client.get("/api/teams/tm-ghost-484")
        self.assertEqual(ghost.status_code, 404)
        self.assertEqual(ghost.json(), {"error": "team_not_found"})
        for hidden_team in ("tm-b", "tm-free", "tm-off"):
            resp = await self.client.get("/api/teams/" + hidden_team)
            self.assertEqual(resp.status_code, 404, hidden_team)
            self.assertEqual(resp.json(), ghost.json(), "跨范围团队与不存在团队同响应：" + hidden_team)
            self.assertNotIn(hidden_team, resp.text)
        # 按范围外组织筛选返回空，不泄露存在性。
        filtered = await self.client.get("/api/teams?org=org-b")
        self.assertEqual(filtered.status_code, 200, filtered.text)
        self.assertEqual(filtered.json()["teams"], [])
        self.assertNotIn("tm-b", filtered.text)

        # 组织成员（普通成员/团队管理员）与 internal_member 同样只看到本组织团队。
        for account_id, login, kind in (
            ("acct-member", "member-a", "external"),
            ("acct-teama", "teamadmin-a", "external"),
            ("acct-intmember", "intmember484", "internal"),
        ):
            with self.subTest(account=account_id):
                self._use(account_id, login, kind)
                rows = team_rows((await self.client.get("/api/teams")).json())
                self.assertEqual(
                    set(rows), {"tm-a", "tm-a2", "tm-migrate", "tm-del-a", "tm-del-fail"}, account_id
                )
                text = json.dumps(rows, ensure_ascii=False)
                for hidden in ("org-b", "tm-b", "tm-free", "tm-off", "k-b-1", "u-other-org"):
                    self.assertNotIn(hidden, text, (account_id, hidden))
                self.assertEqual((await self.client.get("/api/teams/tm-b")).status_code, 404, account_id)

    async def test_ac2_ac3_ac5_team_detail_masks_cross_scope_key_attribution_for_restricted_roles(self):
        # 最小夹具：tm-a（org-a）下密钥 k-a-cross-proj 的项目 p-b-1 属于 org-b。
        self._add_cross_scope_project_and_key()
        cross_sentinels = (
            "SENTINEL-HASH-484-CROSS-PROJ",
            "SENTINEL-PREFIX-484-CROSS-PROJ",
        )

        # 平台超管保持原始展示：可见密钥、计数与跨范围项目标识均原样返回。
        self._use_root()
        root = (await self.client.get("/api/teams/tm-a")).json()
        root_keys = {key["id"]: key for key in root["keys"]}
        self.assertIn("k-a-cross-proj", root_keys)
        cross_root = root_keys["k-a-cross-proj"]
        self.assertEqual(cross_root["project_id"], "p-b-1", "平台超管保持原始项目标识")
        self.assertEqual(cross_root["team_id"], "tm-a")
        self.assertEqual(cross_root["organization_id"], "org-a")
        self.assertEqual(cross_root["subject_id"], "tm-a")
        self.assertEqual(len(root_keys), 3)
        root_listed = {row["id"]: row for row in (await self.client.get("/api/teams")).json()["teams"]}
        self.assertEqual(root_listed["tm-a"]["key_count"], 3)
        self.assertNotIn(cross_sentinels[0], json.dumps(root, ensure_ascii=False))

        # 受限角色（绑定组织管理员/团队管理员）：行可见性与计数不变，
        # 跨范围项目标识按 #143 D-3 的 attribution_maps/mask_key_attribution 口径清空；
        # 可见范围内的团队/组织/成员标识保留。
        for account_id, login, kind in (
            ("acct-orgadmin-a", "orgadmin-a", "external"),
            ("acct-teama", "teamadmin-a", "external"),
        ):
            with self.subTest(account=account_id):
                self._use(account_id, login, kind)
                detail = await self.client.get("/api/teams/tm-a")
                self.assertEqual(detail.status_code, 200, detail.text)
                data = detail.json()
                keys = {key["id"]: key for key in data["keys"]}
                self.assertEqual(set(keys), set(root_keys), "密钥可见集合不变：" + account_id)
                self.assertEqual(len(data["keys"]), 3, "脱敏不改变密钥计数")
                self.assertEqual(len(data["members"]), 3, "成员计数不变")
                self.assertEqual(len(data["projects"]), 1, "项目计数不变")
                cross = keys["k-a-cross-proj"]
                self.assertIsNone(cross.get("project_id"), "跨范围项目标识 p-b-1 必须清空")
                self.assertEqual(cross.get("team_id"), "tm-a", "本组织可见团队标识保留")
                self.assertEqual(cross.get("organization_id"), "org-a")
                self.assertEqual(cross.get("subject_id"), "tm-a", "可见团队主体标识保留")
                self.assertEqual(keys["k-a-1"].get("team_id"), "tm-a")
                self.assertIsNone(keys["k-a-1"].get("project_id"))
                self.assertEqual(keys["k-a-sa"].get("subject_id"), "tm-a")
                serialized = json.dumps(data, ensure_ascii=False)
                for hidden in ("p-b-1", "项目 B1", "tm-b", "org-b", "k-b-1", "u-other-org"):
                    self.assertNotIn(hidden, serialized, "受限角色团队详情不展示范围外标识：" + hidden)
                for sentinel in cross_sentinels:
                    self.assertNotIn(sentinel, serialized, "团队详情不返回密钥哈希/前缀")
                listed = {
                    row["id"]: row for row in (await self.client.get("/api/teams")).json()["teams"]
                }
                self.assertEqual(listed["tm-a"]["key_count"], 3, "列表密钥计数与详情一致")
                self.assertEqual(listed["tm-a"]["member_count"], 3)
                self.assertEqual(listed["tm-a"]["project_count"], 1)
                self.assertNotIn("p-b-1", json.dumps(listed, ensure_ascii=False))

    # ── AC-4：删除后不可访问与审计快照形状（真实引用与快照写入由 Rust 用例覆盖） ──

    async def test_ac4_delete_removes_team_from_directory_and_not_found_with_snapshot(self):
        self._use_root()
        _, deleted, _, _ = await self._plan_and_apply(
            [{"op": "team.delete", "id": "tm-del-b"}], reason="删除无引用团队", reauth=True
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["exit_code"], 0)
        self.assertEqual(self.reload_calls, 0)
        detail = await self.client.get("/api/teams/tm-del-b")
        self.assertEqual(detail.status_code, 404, detail.text)
        self.assertEqual(detail.json(), {"error": "team_not_found"})
        ids = {row["id"] for row in (await self.client.get("/api/teams")).json()["teams"]}
        self.assertNotIn("tm-del-b", ids)
        self.assertIn("tm-b", ids, "不误伤其他团队")

        # 跨组织与不存在团队返回同一 404 响应，不泄露存在性。
        self._use("acct-orgadmin-a", "orgadmin-a")
        cross = await self.client.get("/api/teams/tm-b")
        ghost = await self.client.get("/api/teams/tm-ghost-484")
        self.assertEqual(cross.status_code, 404)
        self.assertEqual(ghost.status_code, 404)
        self.assertEqual(cross.json(), ghost.json())
        self.assertEqual(cross.json(), {"error": "team_not_found"})

        # 成功删除审计含完整快照（独立团队显式 null 为另一条用例核对），经 /api/changes 透传；旧行保持旧形状。
        self._use_root()
        changes = (await self.client.get("/api/changes?limit=200")).json()
        delete_rows = [row for row in changes["changes"] if any(
            c.get("op") == "team.delete" and c.get("id") == "tm-del-b" for c in row.get("changes") or []
        )]
        self.assertEqual(len(delete_rows), 1, changes)
        change = next(c for c in delete_rows[0]["changes"] if c.get("id") == "tm-del-b")
        self.assertEqual(change["diff"].get("enabled"), [True, False], "既有 diff 保留")
        snapshot = change.get("snapshot") or {}
        self.assertEqual(snapshot.get("id"), "tm-del-b")
        self.assertEqual(snapshot.get("organization_id"), "org-b")
        self.assertEqual(snapshot.get("name"), "待删团队 B")
        self.assertEqual(snapshot.get("enabled"), True)
        self.assertTrue(all(key in snapshot for key in (
            "id", "organization_id", "name", "team_alias", "description", "models", "enabled"
        )), snapshot)
        self.assertNotIn("tenant_id", snapshot)
        self._assert_no_sensitive(json.dumps(changes, ensure_ascii=False))

    # ── AC-5：团队生命周期审计 scope 与可见范围 ──────────────────────────────

    async def test_ac5_team_lifecycle_audit_scope_union_independent_visibility_and_old_rows(self):
        self._use_root()
        change_ids = {}

        _, created, _, _ = await self._plan_and_apply(
            [{
                "op": "team.upsert", "id": "tm-audit-created", "organization_id": "org-a",
                "name": "审计新建团队", "team_alias": "aud", "description": "审计", "enabled": True,
            }],
            reason="团队审计-新建",
        )
        self.assertEqual(created.status_code, 200, created.text)
        change_ids["created"] = created.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-a"], "新建团队写入所属组织")

        _, edited, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-a", "organization_id": "org-a", "name": "团队 A 改名", "enabled": True}],
            reason="团队审计-编辑",
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        change_ids["edited"] = edited.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-a"])

        _, migrated, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-migrate", "organization_id": "org-b", "name": "迁移团队", "enabled": True}],
            reason="团队审计-迁移",
        )
        self.assertEqual(migrated.status_code, 200, migrated.text)
        change_ids["migrated"] = migrated.json()["change_id"]
        self.assertEqual(
            self._calls()[-1]["doc"].get("affected_orgs"), ["org-a", "org-b"], "迁移团队记前后两组织并集"
        )

        _, disabled, _, _ = await self._plan_and_apply(
            [{"op": "team.disable", "id": "tm-b"}], reason="团队审计-停用"
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        change_ids["disabled"] = disabled.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-b"])
        _, enabled, _, _ = await self._plan_and_apply(
            [{"op": "team.enable", "id": "tm-b"}], reason="团队审计-启用"
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        change_ids["enabled"] = enabled.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-b"])

        _, deleted, _, _ = await self._plan_and_apply(
            [{"op": "team.delete", "id": "tm-del-a"}], reason="团队审计-删除", reauth=True
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        change_ids["deleted"] = deleted.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-a"])

        # 独立团队四类操作 scope 保持空。
        _, free_created, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-audit-free", "organization_id": None, "name": "审计独立", "enabled": True}],
            reason="独立团队-新建",
        )
        self.assertEqual(free_created.status_code, 200, free_created.text)
        change_ids["free_created"] = free_created.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), [])
        _, free_disabled, _, _ = await self._plan_and_apply(
            [{"op": "team.disable", "id": "tm-free"}], reason="独立团队-停用"
        )
        self.assertEqual(free_disabled.status_code, 200, free_disabled.text)
        change_ids["free_disabled"] = free_disabled.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), [])
        _, free_enabled, _, _ = await self._plan_and_apply(
            [{"op": "team.enable", "id": "tm-free"}], reason="独立团队-启用"
        )
        self.assertEqual(free_enabled.status_code, 200, free_enabled.text)
        change_ids["free_enabled"] = free_enabled.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), [])
        _, free_deleted, _, _ = await self._plan_and_apply(
            [{"op": "team.delete", "id": "tm-del-free"}], reason="独立团队-删除", reauth=True
        )
        self.assertEqual(free_deleted.status_code, 200, free_deleted.text)
        change_ids["free_deleted"] = free_deleted.json()["change_id"]
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), [])

        audits = {row["change_id"]: row for row in self._audit_rows()}
        for key in ("created", "edited", "deleted"):
            row = audits[change_ids[key]]
            self.assertEqual(row["scope"], "org-a", key)
            self.assertEqual(row["category"], "permission", key)
        self.assertEqual(audits[change_ids["migrated"]]["scope"], "org-a,org-b")
        for key in ("disabled", "enabled"):
            self.assertEqual(audits[change_ids[key]]["scope"], "org-b", key)
        for key in ("free_created", "free_disabled", "free_enabled", "free_deleted"):
            self.assertEqual(audits[change_ids[key]]["scope"], "", key)

        # 绑定组织管理员 A：/api/changes 只看到本组织团队审计（含迁移并集）；看不到 org-b 专属与独立团队。
        # #143 K6：受限角色响应 scope 只留可见组织；DB admin_changes.scope 仍为原始 "org-a,org-b"（见上方审计库断言）。
        self._use("acct-orgadmin-a", "orgadmin-a")
        rows_a = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        for key in ("created", "edited", "migrated", "deleted"):
            self.assertIn(change_ids[key], rows_a, key)
            self.assertEqual(rows_a[change_ids[key]]["scope"], ["org-a"], key)
        for key in ("disabled", "enabled", "free_created", "free_disabled", "free_enabled", "free_deleted"):
            self.assertNotIn(change_ids[key], rows_a, key)
        timeline_a = (await self.client.get("/api/teams/tm-audit-created")).json()["timeline"]
        self.assertTrue(
            any(
                event.get("source") == "change"
                and event.get("change_id") == change_ids["created"]
                and "team.upsert" in (event.get("ops") or [])
                for event in timeline_a
            ),
            timeline_a,
        )
        self.assertEqual((await self.client.get("/api/teams/tm-migrate")).status_code, 404, "迁移后原组织管理员不能读团队详情")
        self.assertEqual((await self.client.get("/api/teams/tm-audit-free")).status_code, 404, "独立团队不在组织范围")

        # 绑定组织管理员 B：看到迁移（并集含 org-b）与 org-b 停用/启用，看不到 org-a 与独立团队。
        self._use("acct-orgadmin-b", "orgadmin-b")
        rows_b = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        self.assertIn(change_ids["migrated"], rows_b)
        self.assertIn(change_ids["disabled"], rows_b)
        self.assertIn(change_ids["enabled"], rows_b)
        for key in ("created", "edited", "deleted", "free_created", "free_deleted"):
            self.assertNotIn(change_ids[key], rows_b, key)
        for key in ("migrated", "disabled", "enabled"):
            self.assertEqual(rows_b[change_ids[key]]["scope"], ["org-b"], "#143 K6：B 视角只留可见组织 " + key)
        timeline_b = (await self.client.get("/api/teams/tm-b")).json()["timeline"]
        for key in ("disabled", "enabled"):
            self.assertTrue(
                any(event.get("change_id") == change_ids[key] for event in timeline_b if event.get("source") == "change"),
                timeline_b,
            )
        migrated_timeline = (await self.client.get("/api/teams/tm-migrate")).json()["timeline"]
        self.assertTrue(
            any(
                event.get("source") == "change"
                and event.get("change_id") == change_ids["migrated"]
                and "team.upsert" in (event.get("ops") or [])
                for event in migrated_timeline
            ),
            "迁移后新组织管理员在团队详情时间线可见",
        )

        # 第三组织管理员：这些审计都不可见。
        self._use("acct-orgadmin-c", "orgadmin-c")
        rows_c = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        for key in ("created", "edited", "migrated", "disabled", "enabled", "deleted",
                    "free_created", "free_disabled", "free_enabled", "free_deleted"):
            self.assertNotIn(change_ids[key], rows_c, key)

        # 平台超管看到全部（含独立团队）。
        self._use_root()
        rows_root = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        for key, cid in change_ids.items():
            self.assertIn(cid, rows_root, key)
        self.assertEqual(rows_root[change_ids["migrated"]]["scope"], ["org-a", "org-b"], "平台超管保留原始并集 scope")
        self.assertEqual(rows_root[change_ids["created"]]["scope"], ["org-a"], "平台超管保留原始单组织 scope")
        self.assertEqual(rows_root[change_ids["free_created"]]["scope"], [], "独立团队 scope 为空")

        # 团队管理员（org_member）无变更来源：/api/changes 403，团队详情时间线不含 change 事件。
        self._use("acct-teama", "teamadmin-a")
        admin_changes = await self.client.get("/api/changes")
        self.assertEqual(admin_changes.status_code, 403, admin_changes.text)
        self.assertEqual(admin_changes.json().get("action"), "audit.read")
        team_admin_detail = await self.client.get("/api/teams/tm-audit-created")
        self.assertEqual(team_admin_detail.status_code, 200, team_admin_detail.text)
        self.assertFalse(
            [event for event in team_admin_detail.json()["timeline"] if event.get("source") == "change"],
            "团队管理员无 audit.read 不返回变更来源",
        )

        # 普通组织成员同上无审计来源。
        self._use("acct-member", "member-a")
        self.assertFalse(
            [event for event in (await self.client.get("/api/teams/tm-audit-created")).json()["timeline"]
             if event.get("source") == "change"]
        )

        # 绑定组织管理员 /api/changes 里新快照与旧审计行兼容：旧行原样返回、不补 snapshot。
        self._use_root()
        audit_rows = self._audit_rows()
        ts = audit_rows[-1]["ts"]
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute(
                "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, "
                "ops_json, result, category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "c_legacy_team_delete_484", "legacy-hash", ts, "admin", "127.0.0.1", "旧审计行",
                    json.dumps([{"op": "team.delete", "id": "tm-legacy"}], ensure_ascii=False),
                    "applied", "permission", "org-a", "",
                    json.dumps([{"op": "team.delete", "id": "tm-legacy", "diff": {"enabled": [True, False]}}]),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        self._use("acct-orgadmin-a", "orgadmin-a")
        legacy_rows = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        self.assertIn("c_legacy_team_delete_484", legacy_rows)
        legacy_entry = legacy_rows["c_legacy_team_delete_484"]["changes"][0]
        self.assertEqual(legacy_entry["diff"], {"enabled": [True, False]})
        self.assertNotIn("snapshot", legacy_entry, "旧审计行不迁移、不回填 snapshot")
        # 新删除快照（独立团队显式 null）对平台超管可见。
        self._use_root()
        root_rows = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        free_entry = root_rows[change_ids["free_deleted"]]["changes"][0]
        self.assertIn("snapshot", free_entry)
        self.assertIn("organization_id", free_entry["snapshot"])
        self.assertIsNone(free_entry["snapshot"]["organization_id"], "独立团队 organization_id 显式 null")
        org_entry = root_rows[change_ids["deleted"]]["changes"][0]
        self.assertEqual(org_entry["snapshot"]["organization_id"], "org-a")
        self.assertNotIn("tenant_id", org_entry["snapshot"])
        self._assert_no_sensitive(json.dumps([root_rows, legacy_rows], ensure_ascii=False))

        # 影响面不可用时仍写入已解析的团队组织。
        unavailable_impact = {
            "model_groups": [], "window_days": main.IMPACT_WINDOW_DAYS,
            "available": False, "reason": "usage_db_not_configured",
            "organizations": [], "keys": 0, "calls": 0,
            **main.timezone_fields(main._usage_offset_minutes()),
        }
        self._use_root()
        with mock.patch.object(main, "_estimate_impact", return_value=unavailable_impact):
            unavailable = await self._plan(
                [{"op": "team.disable", "id": "tm-a2"}], reason="影响面不可用但团队生命周期操作"
            )
        self.assertEqual(unavailable.status_code, 200, unavailable.text)
        self.assertFalse(unavailable.json()["impact"]["available"])
        self.assertEqual(self._calls()[-1]["doc"].get("affected_orgs"), ["org-a"])

        # 报告里解析不到团队组织（旧网关/无归属字段）时 scope 保持空，不影响计划。
        captured = {}

        async def report_without_org(doc, plan_only):
            captured["doc"] = doc
            return 0, {
                "ok": True, "mode": "plan", "change_id": doc.get("change_id"), "replayed": False,
                "exit_code": 0, "changes": [{"op": "team.upsert", "id": "tm-x", "before": None,
                                              "after": {"id": "tm-x", "enabled": True}}],
                "errors": [], "reload_required": False,
            }, None, None

        with mock.patch.object(main, "_run_admin", side_effect=report_without_org):
            no_org = await self._plan(
                [{"op": "team.upsert", "id": "tm-x", "organization_id": "org-a", "enabled": True}],
                reason="报告无组织字段",
            )
        self.assertEqual(no_org.status_code, 200, no_org.text)
        self.assertEqual(captured["doc"].get("affected_orgs"), [], "解析不到组织时 scope 保持空")

    # ── AC-5：可见行内跨范围归属标识/来源字段展示口径（审计、时间线与引用清单） ──

    async def test_ac5_changes_visible_rows_hide_cross_scope_attribution_and_keep_superadmin_raw(self):
        def row_text(row: dict) -> str:
            return json.dumps(row, ensure_ascii=False)

        self._use_root()
        change_ids: dict[str, str] = {}
        _, created, _, _ = await self._plan_and_apply(
            [{
                "op": "team.upsert", "id": "tm-audit-a", "organization_id": "org-a",
                "name": "审计组织 A 团队", "team_alias": "aud-a", "enabled": True,
            }],
            reason="归属标识-新建 A",
        )
        self.assertEqual(created.status_code, 200, created.text)
        change_ids["created"] = created.json()["change_id"]
        _, migrated, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-migrate", "organization_id": "org-b", "name": "迁移团队", "enabled": True}],
            reason="归属标识-迁移",
        )
        self.assertEqual(migrated.status_code, 200, migrated.text)
        change_ids["migrated"] = migrated.json()["change_id"]
        _, disabled, _, _ = await self._plan_and_apply(
            [{"op": "team.disable", "id": "tm-b"}], reason="归属标识-停用 B"
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        change_ids["disabled"] = disabled.json()["change_id"]
        _, free_created, _, _ = await self._plan_and_apply(
            [{"op": "team.upsert", "id": "tm-audit-free", "organization_id": None, "name": "审计独立团队", "enabled": True}],
            reason="归属标识-新建独立团队",
        )
        self.assertEqual(free_created.status_code, 200, free_created.text)
        change_ids["free_created"] = free_created.json()["change_id"]
        _, free_deleted, _, _ = await self._plan_and_apply(
            [{"op": "team.delete", "id": "tm-del-free"}], reason="归属标识-删除独立团队", reauth=True
        )
        self.assertEqual(free_deleted.status_code, 200, free_deleted.text)
        change_ids["free_deleted"] = free_deleted.json()["change_id"]
        _, deleted, _, _ = await self._plan_and_apply(
            [{"op": "team.delete", "id": "tm-del-a"}], reason="归属标识-删除 A", reauth=True
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        change_ids["deleted"] = deleted.json()["change_id"]

        # 绑定组织管理员 A：只看到 scope 含 org-a 的团队生命周期行；行内不含范围外团队/项目/密钥/用户标识。
        self._use("acct-orgadmin-a", "orgadmin-a")
        rows_a = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        self.assertEqual(
            {key for key, cid in change_ids.items() if cid in rows_a}, {"created", "migrated", "deleted"}
        )
        for key in ("created", "migrated", "deleted"):
            row = rows_a[change_ids[key]]
            self.assertIn("org-a", row.get("scope") or [], key)
            self.assertTrue(all(org in ("org-a", "org-b") for org in row.get("scope") or []), key)
            text = row_text(row)
            for hidden in (
                "tm-b", "tm-free", "tm-audit-free", "tm-del-free", "org-c",
                "p-a-1", "p-b-1", "k-a-1", "k-a-sa", "k-b-1", "u-other-org", "u-member-a",
            ):
                self.assertNotIn(hidden, text, (key, hidden))
        snapshot_a = rows_a[change_ids["deleted"]]["changes"][0]["snapshot"]
        self.assertEqual(
            set(snapshot_a),
            {"id", "organization_id", "name", "team_alias", "description", "models", "enabled"},
            "快照只含团队自身非机密字段",
        )
        self.assertEqual(snapshot_a["organization_id"], "org-a", "受限角色可见快照只含本组织归属")
        self.assertNotIn("tenant_id", snapshot_a)

        # 绑定组织管理员 B：只看到 scope 含 org-b 的行（迁移并集与 org-b 停用），看不到 org-a 与独立团队。
        self._use("acct-orgadmin-b", "orgadmin-b")
        rows_b = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        self.assertEqual(
            {key for key, cid in change_ids.items() if cid in rows_b}, {"migrated", "disabled"}
        )
        for key in ("migrated", "disabled"):
            row = rows_b[change_ids[key]]
            self.assertIn("org-b", row.get("scope") or [], key)
            text = row_text(row)
            for hidden in (
                "tm-audit-a", "tm-del-a", "tm-audit-free", "tm-del-free", "org-c",
                "p-a-1", "p-b-1", "k-a-1", "k-b-1", "u-other-org",
            ):
                self.assertNotIn(hidden, text, (key, hidden))

        # 第三组织管理员看不到任一团队生命周期行。
        self._use("acct-orgadmin-c", "orgadmin-c")
        rows_c = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        for key, cid in change_ids.items():
            self.assertNotIn(cid, rows_c, key)

        # 平台超管看到全部（含独立团队），保持原始展示与独立团队显式 null。
        self._use_root()
        rows_root = self._changes_by_id((await self.client.get("/api/changes?limit=200")).json())
        for key, cid in change_ids.items():
            self.assertIn(cid, rows_root, key)
        free_entry = rows_root[change_ids["free_deleted"]]["changes"][0]
        self.assertIn("snapshot", free_entry)
        self.assertIsNone(free_entry["snapshot"]["organization_id"], "独立团队快照 organization_id 显式 null")
        self.assertEqual(free_entry["snapshot"]["name"], "待删独立团队")
        self.assertNotIn("tenant_id", free_entry["snapshot"])
        root_migrated = rows_root[change_ids["migrated"]]
        self.assertEqual(root_migrated["scope"], ["org-a", "org-b"])
        self.assertIn("org-b", row_text(root_migrated), "平台超管保持原始迁移组织展示")
        self._assert_no_sensitive(json.dumps([rows_root, rows_a, rows_b], ensure_ascii=False))

        # 团队详情时间线：change 事件的 ops 只含操作名，不含跨范围团队/项目/密钥/用户标识。
        self._use("acct-orgadmin-a", "orgadmin-a")
        timeline = (await self.client.get("/api/teams/tm-audit-a")).json()["timeline"]
        change_events = [event for event in timeline if event.get("source") == "change"]
        self.assertTrue(any(event.get("change_id") == change_ids["created"] for event in change_events), timeline)
        for event in change_events:
            self.assertTrue(
                all(isinstance(op, str) and op.startswith("team.") for op in event.get("ops") or []),
                event,
            )
            text = json.dumps(event, ensure_ascii=False)
            for hidden in (
                "tm-b", "tm-free", "tm-audit-free", "org-b", "org-c",
                "p-a-1", "p-b-1", "k-a-1", "k-b-1", "u-other-org",
            ):
                self.assertNotIn(hidden, text, "时间线事件不展示范围外归属/来源标识：" + hidden)

        # 删除引用清单：本组织团队的项目/密钥编号与名称别名原样返回；跨组织与不存在团队同 403 不泄露存在性。
        ref_errors = [
            "团队下还有项目引用（1 个），先清理再删除：p-a-1（项目 A1）",
            "团队下还有密钥引用（1 个），先清理再删除：k-a-1（团队密钥一）",
        ]
        report = {
            "ok": False, "mode": "plan", "change_id": "c_refs_484", "replayed": False,
            "exit_code": 2, "changes": [], "errors": list(ref_errors), "reload_required": False,
        }
        self._use("acct-orgadmin-a", "orgadmin-a")
        with mock.patch.object(
            main, "_run_admin", new=mock.AsyncMock(return_value=(2, report, None, None))
        ) as run_admin:
            planned = await self._plan(
                [{"op": "team.delete", "id": "tm-a"}], reason="引用清单展示（本组织团队）"
            )
            self.assertEqual(planned.status_code, 200, planned.text)
            body = planned.json()
            self.assertFalse(body["report"]["ok"])
            self.assertEqual(
                body["report"]["errors"], ref_errors, "引用清单原样返回本团队项目/密钥编号与名称别名"
            )
            self.assertIsNone(body["change_token"], "引用未清理不签发确认令牌")
            self.assertTrue(body["reauth"]["required"])
            text = json.dumps(body, ensure_ascii=False)
            for hidden in ("p-b-1", "k-b-1", "org-b", "tm-b", "u-other-org"):
                self.assertNotIn(hidden, text, "引用清单不展示范围外标识：" + hidden)
            self._assert_no_sensitive(text)
            calls_before = run_admin.call_count
            cross = await self._plan([{"op": "team.delete", "id": "tm-b"}], reason="跨组织删除")
            ghost = await self._plan([{"op": "team.delete", "id": "tm-ghost-484"}], reason="不存在团队删除")
            self.assertEqual(cross.status_code, 403, cross.text)
            self.assertEqual(ghost.status_code, 403, ghost.text)
            self.assertEqual(cross.json(), ghost.json(), "跨组织与不存在团队同响应不泄露存在性")
            for hidden in ("tm-b", "org-b"):
                self.assertNotIn(hidden, cross.text)
            self.assertEqual(run_admin.call_count, calls_before, "范围拒绝不调用网关")

        # 平台超管保持原始引用清单展示。
        self._use_root()
        with mock.patch.object(
            main, "_run_admin", new=mock.AsyncMock(return_value=(2, report, None, None))
        ):
            planned_root = await self._plan(
                [{"op": "team.delete", "id": "tm-a"}], reason="引用清单展示（平台超管）"
            )
        self.assertEqual(planned_root.status_code, 200, planned_root.text)
        self.assertEqual(
            planned_root.json()["report"]["errors"], ref_errors, "平台超管保持原始引用清单"
        )

    # ── AC-5：二次验证零点与正确通过 ─────────────────────────────────────────

    async def test_ac5_team_delete_reauth_cancel_missing_wrong_expired_reused_zero_change(self):
        self._use_root()
        before = self._state_snapshot()
        plan = await self._plan([{"op": "team.delete", "id": "tm-del-fail"}], reason="删除团队二次验证")
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body["report"].get("errors"))
        self.assertEqual(body["reauth"], {
            "required": True, "ops": ["team.delete"], "ttl_seconds": main.REAUTH_TTL_SECONDS,
        })
        token = body["change_token"]
        self.assertTrue(token)
        # 取消：只预览不应用，零变化、零 apply 调用。
        self.assertTrue(all(call["plan"] for call in self._calls()), "取消只做过预览")
        self.assertEqual(self._state_snapshot(), before)

        # 缺少二次验证。
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(self._state_snapshot(), before)

        # 错误密码。
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertEqual(self._state_snapshot(), before)

        # 错误/伪造凭证。
        forged = await self._apply(token, "forged-reauth-token-484")
        self.assertEqual(forged.status_code, 403, forged.text)
        self.assertEqual(forged.json()["error"], "reauth_invalid")
        self.assertEqual(self._state_snapshot(), before)

        # 过期凭证：把已签发凭证的 expires_at 置为过去（相对当前由库内比较，不写死日历日期）。
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        expired_proof = issued.json()["reauth_token"]
        conn = sqlite3.connect(self.admin)
        try:
            conn.execute("UPDATE admin_reauth_tokens SET expires_at = 1 WHERE account_id = ?", (self.root_id,))
            conn.commit()
        finally:
            conn.close()
        expired = await self._apply(token, expired_proof)
        self.assertEqual(expired.status_code, 403, expired.text)
        self.assertEqual(expired.json()["error"], "reauth_expired")
        self.assertEqual(self._state_snapshot(), before)

        # 重复使用：应用失败（模拟并发拒绝）后凭证已核销，重试零变化；重新验证后成功一次。
        self._slow_fail_flag("tm-del-fail")
        proof = await self._proof_for(token)
        failed = await self._apply(token, proof)
        self.assertEqual(failed.status_code, 422, failed.text)
        self.assertEqual(failed.json()["exit_code"], 2)
        self.assertIn(token, self.plans, "应用失败保留计划可重试")
        self.assertIn("tm-del-fail", [row[0] for row in self._keys_rows("SELECT id FROM teams")])
        reused = await self._apply(token, proof)
        self.assertEqual(reused.status_code, 403, reused.text)
        self.assertEqual(reused.json()["error"], "reauth_consumed")
        self.assertIn("tm-del-fail", [row[0] for row in self._keys_rows("SELECT id FROM teams")])

        self._slow_fail_flag(None)
        fresh = await self._proof_for(token)
        applied = await self._apply(token, fresh)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertNotIn("tm-del-fail", [row[0] for row in self._keys_rows("SELECT id FROM teams")])
        replay = await self._apply(token, fresh)
        self.assertEqual(replay.status_code, 422, "同一计划不能重复应用")
        self.assertIn(replay.json()["error"], ("change_token_used", "change_token_invalid"))
        self.assertEqual(self.reload_calls, 0, "身份库改动不重载")

        events = await self.client.get("/api/auth/events?limit=100")
        self.assertEqual(events.status_code, 200, events.text)
        serialized = json.dumps(events.json(), ensure_ascii=False)
        for secret in (PASSWORD, WRONG_PASSWORD, proof, fresh):
            self.assertNotIn(secret, serialized, "认证事件不记口令与二次验证凭证明文")
        self._assert_no_sensitive(
            json.dumps(events.json(), ensure_ascii=False)
            + json.dumps((await self.client.get("/api/changes?limit=200")).json(), ensure_ascii=False)
        )

    # ── AC-5：角色范围、无入口与权限矩阵不变 ────────────────────────────────

    async def test_ac5_role_scope_no_chat_and_permission_matrix_unchanged(self):
        # 权限矩阵与敏感操作清单不变。
        self.assertTrue(perm.evaluate("platform_admin", "team.write").allowed)
        self.assertTrue(perm.evaluate("org_admin", "team.write", bound=True).allowed)
        self.assertFalse(perm.evaluate("org_admin", "team.write", bound=False).allowed)
        self.assertTrue(perm.evaluate("org_member", "team.write", bound=True).allowed)
        for role in ("ops", "cost_admin", "internal_readonly", "internal_member", "machine"):
            self.assertFalse(perm.evaluate(role, "team.write", bound=True).allowed, role)
        self.assertFalse(perm.evaluate("org_admin", "chat.use").allowed)
        self.assertFalse(perm.evaluate("org_member", "chat.use").allowed)
        self.assertFalse(perm.evaluate("internal_member", "chat.use", bound=True).allowed)
        self.assertTrue(perm.evaluate("org_admin", "audit.read", bound=True).allowed)
        self.assertFalse(perm.evaluate("org_member", "audit.read", bound=True).allowed)
        self.assertEqual(main._sensitive_ops([
            {"op": "team.upsert"}, {"op": "team.disable"}, {"op": "team.enable"},
        ]), [])
        self.assertEqual(main._sensitive_ops([{"op": "team.delete", "id": "tm-a"}]), ["team.delete"])
        self.assertIn("team.delete", main.SENSITIVE_CHANGE_OPS)

        # 平台超管两线可用：chat 可用，全部团队生命周期计划通过（删除需二次验证）。
        self._use_root()
        self.assertEqual((await self.client.get("/api/chat/info")).status_code, 200)
        for op in (
            {"op": "team.upsert", "id": "tm-b", "organization_id": "org-b", "name": "超管改 B", "enabled": True},
            {"op": "team.disable", "id": "tm-free"},
            {"op": "team.enable", "id": "tm-free"},
        ):
            resp = await self._plan([op], reason="平台超管全量")
            self.assertEqual(resp.status_code, 200, (op, resp.text))
            self.assertTrue(resp.json()["report"]["ok"], resp.json()["report"].get("errors"))
        delete_plan = await self._plan([{"op": "team.delete", "id": "tm-del-b"}], reason="平台超管删除计划")
        self.assertEqual(delete_plan.status_code, 200, delete_plan.text)
        self.assertTrue(delete_plan.json()["reauth"]["required"])

        # 绑定组织管理员：仅本组织团队；跨组织与不存在团队同一拒绝不泄露；无 ChatUI。
        self._use("acct-orgadmin-a", "orgadmin-a")
        self.assertEqual((await self.client.get("/api/chat/info")).status_code, 403)
        for op in (
            {"op": "team.upsert", "id": "tm-x-a", "organization_id": "org-a", "name": "A 新团队", "enabled": True},
            {"op": "team.disable", "id": "tm-a2"},
            {"op": "team.enable", "id": "tm-a2"},
            {"op": "team.delete", "id": "tm-del-a"},
        ):
            with self.subTest(allowed=op):
                resp = await self._plan([op], reason="组织管理员生命周期计划")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertTrue(resp.json()["report"]["ok"], resp.json()["report"].get("errors"))
                if op["op"] == "team.delete":
                    self.assertTrue(resp.json()["reauth"]["required"])
        cross = await self._plan([{"op": "team.disable", "id": "tm-b"}], reason="跨组织停用")
        ghost = await self._plan([{"op": "team.disable", "id": "tm-ghost-484"}], reason="不存在团队停用")
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(ghost.status_code, 403, ghost.text)
        self.assertEqual(cross.json(), ghost.json(), "跨组织与不存在团队同响应不泄露存在性")
        self.assertEqual(cross.json().get("reason"), "out_of_scope")

        # 负向角色：团队管理员（org_member 且在团队内 admin）、普通成员、internal_member、
        # 无写权限账号直接提交四类团队生命周期操作均 403、零变化、不调用网关。
        before = self._state_snapshot()
        calls_before = len(self._calls())
        lifecycle_ops = (
            {"op": "team.upsert", "id": "tm-a", "organization_id": "org-a", "name": "越权改", "enabled": True},
            {"op": "team.disable", "id": "tm-a"},
            {"op": "team.enable", "id": "tm-a"},
            {"op": "team.delete", "id": "tm-a"},
        )
        for account_id, login, kind in (
            ("acct-teama", "teamadmin-a", "external"),
            ("acct-member", "member-a", "external"),
            ("acct-intmember", "intmember484", "internal"),
        ):
            self._use(account_id, login, kind)
            self.assertEqual((await self.client.get("/api/chat/info")).status_code, 403)
            for op in lifecycle_ops:
                with self.subTest(account=account_id, op=op["op"]):
                    denied = await self._plan([op], reason="组织角色越权改团队本身")
                    self.assertEqual(denied.status_code, 403, denied.text)
            # 团队管理员在本团队维护团队成员仍允许（对照；其它组织角色不允许）。
            member_plan = await self._plan(
                [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member-b", "role": "user", "enabled": True}],
                reason="团队管理员维护本团队成员",
            )
            if account_id == "acct-teama":
                self.assertEqual(member_plan.status_code, 200, member_plan.text)
            else:
                self.assertEqual(member_plan.status_code, 403, member_plan.text)

        for account_id, login in (
            ("acct-readonly", "readonly484"),
            ("acct-ops", "ops484"),
            ("acct-cost", "cost484"),
        ):
            self._use(account_id, login, "internal")
            for op in lifecycle_ops:
                with self.subTest(account=account_id, op=op["op"]):
                    denied = await self._plan([op], reason="无写权限直接提交")
                    self.assertEqual(denied.status_code, 403, denied.text)
                    self.assertEqual(denied.json().get("action"), "team.write")

        after = self._state_snapshot()
        self.assertEqual(after, before, "越权/无权限拒绝零变化")
        # 组织管理员的合法计划不落库（只做过预览），因此零网关 apply 调用、无新增审计。
        self.assertTrue(
            all(call["plan"] for call in self._calls()[calls_before:])
            or len(self._calls()) == calls_before,
            "拒绝与预览请求不触发 apply",
        )
        self.assertEqual(after["audit_count"], before["audit_count"], "拒绝与预览不新增审计")
        self._assert_no_sensitive(json.dumps(after, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
