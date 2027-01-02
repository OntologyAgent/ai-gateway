"""#146 登记 Agent、管理 Agent 密钥、花费与隔离：管理面后端测试。

测试方案：docs/test/146-登记Agent与密钥隔离.md
本文件只放测试、测试夹具(Mock)与网关 admin apply 子进程桩，不改实现；身份库/登记库/用量库/管理库
都是临时 SQLite，时间一律相对当前 UTC 时间生成；密钥材料全部是明显测试哨兵，不写入断言消息之外的证据。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
import server.main as main
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-146-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-146-"
NOTE_SENTINEL = "SENTINEL-NOTE-146-"
PLAINTEXT_SENTINEL = "SENTINEL-PLAINTEXT-146-"
PASSWORD_SENTINEL = "SENTINEL-PASSWORD-146"

STUB_TEMPLATE = r'''#!/usr/bin/env python3
"""#146 测试桩：按网关 admin apply 子进程契约模拟 Agent / 配额 / 密钥签发操作与审计。"""
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone

CONFIG_PATH = __CONFIG_PATH__


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def category_of(ops):
    names = [str(op.get("op") or "") for op in ops if isinstance(op, dict)]
    if names and all(name.startswith("key.") for name in names):
        return "key"
    if names and all(name.startswith("quota.") for name in names):
        return "quota"
    if names and all(
        name.startswith(("agent.", "user.", "team.", "project.", "org.", "dictionary."))
        for name in names
    ):
        return "permission"
    return "config"


def payload_hash(ops):
    canonical = json.dumps(ops, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def insert_audit(conn, doc, ops, result, category, changes_json):
    conn.execute(
        "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason,"
        " ops_json, result, category, scope, detail, changes_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            doc.get("change_id") or "c_unknown",
            payload_hash(ops),
            now_iso(),
            doc.get("actor") or "admin",
            doc.get("source_ip") or "",
            doc.get("reason") or "",
            json.dumps(ops, ensure_ascii=False),
            result,
            category,
            None,
            "",
            changes_json,
        ),
    )


def agent_row(conn, agent_id):
    row = conn.execute(
        "SELECT id, tenant_id, name, enabled, kill_switch FROM agents WHERE id = ?", (agent_id,)
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row[0],
        "tenant_id": row[1],
        "name": row[2],
        "enabled": bool(row[3]),
        "kill_switch": bool(row[4]),
    }


QUOTA_FIELDS = (
    "scope_kind", "scope_id", "period", "max_amount_micros", "max_tokens", "max_requests",
    "rpm", "tpm", "concurrency", "limit_mode", "overage_action", "reason",
)


def quota_row(conn, kind, scope_id):
    row = conn.execute(
        "SELECT " + ", ".join(QUOTA_FIELDS) + " FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
        (kind, scope_id),
    ).fetchone()
    return dict(zip(QUOTA_FIELDS, row)) if row is not None else None


def plan_report(doc, keys_path, registry_path, plan_only):
    ops = doc.get("ops") or []
    changes = []
    errors = []
    issued = {}
    conn = sqlite3.connect(keys_path)
    conn.row_factory = sqlite3.Row
    reg = sqlite3.connect(registry_path)
    reg.row_factory = sqlite3.Row
    try:
        for index, op in enumerate(ops):
            name = str(op.get("op") or "")
            op_errors = []
            if name == "agent.upsert":
                agent_id = str(op.get("id") or "")
                before = agent_row(conn, agent_id)
                tenant_id = str(op.get("tenant_id") or "t1")
                if before is not None and before["tenant_id"] != tenant_id:
                    op_errors.append(
                        "Agent 所属租户建好后不可修改（%s 现在是 %s，不能改成 %s）"
                        % (agent_id, before["tenant_id"], tenant_id)
                    )
                after = {
                    "id": agent_id,
                    "tenant_id": tenant_id,
                    "name": op.get("name"),
                    "enabled": bool(op.get("enabled", True)),
                    "kill_switch": bool(op.get("kill_switch", False)),
                }
                changes.append({"op": "agent.upsert", "id": agent_id, "before": before, "after": after})
            elif name in ("agent.disable", "agent.enable"):
                agent_id = str(op.get("id") or "")
                before = agent_row(conn, agent_id)
                if before is None:
                    op_errors.append("Agent 不存在：" + agent_id)
                    after = None
                else:
                    after = dict(before)
                    after["enabled"] = name == "agent.enable"
                changes.append({"op": name, "id": agent_id, "before": before, "after": after})
            elif name == "key.create":
                agent_id = op.get("agent_id")
                org_id = op.get("organization_id")
                tenant_id = "t1"
                if agent_id:
                    agent = agent_row(conn, str(agent_id))
                    if agent is None:
                        op_errors.append("Agent 不存在：" + str(agent_id))
                    elif not agent["enabled"] or agent["kill_switch"]:
                        op_errors.append("Agent 已停用或被隔离，不能签发密钥：" + str(agent_id))
                    else:
                        tenant_id = agent["tenant_id"]
                if org_id:
                    org = conn.execute(
                        "SELECT enabled, tenant_id FROM organizations WHERE id = ?", (str(org_id),)
                    ).fetchone()
                    if org is None:
                        op_errors.append("组织不存在：" + str(org_id))
                    elif not bool(org[0]):
                        op_errors.append("组织已停用：" + str(org_id))
                key_id = str(op.get("id") or ("vk_" + str(doc.get("change_id") or "c")[-8:]))
                after = None
                if not op_errors:
                    after = {
                        "id": key_id,
                        "tenant_id": tenant_id,
                        "enabled": True,
                        "agent_id": agent_id,
                        "organization_id": org_id,
                    }
                    issued[index] = {
                        "id": key_id,
                        "tenant_id": tenant_id,
                        "agent_id": agent_id,
                        "organization_id": org_id,
                    }
                changes.append({"op": "key.create", "id": key_id, "before": None, "after": after})
            elif name == "quota.upsert":
                kind = str(op.get("scope_kind") or "")
                scope_id = str(op.get("scope_id") or "")
                before = quota_row(reg, kind, scope_id)
                after = {field: op.get(field) for field in QUOTA_FIELDS if field not in ("scope_kind", "scope_id")}
                after = {"scope_kind": kind, "scope_id": scope_id, **after}
                after["reason"] = after.get("reason") or ""
                changes.append(
                    {"op": "quota.upsert", "id": kind + "/" + scope_id, "before": before, "after": after}
                )
            else:
                op_errors.append("测试桩不支持的操作：" + name)
            errors.extend(op_errors)
    finally:
        conn.close()
        reg.close()
    reload_required = bool(not errors and any(str(c["op"]).startswith("quota.") for c in changes))
    report = {
        "ok": not errors,
        "mode": "plan" if plan_only else "apply",
        "change_id": doc.get("change_id"),
        "replayed": False,
        "exit_code": 0 if not errors else 2,
        "changes": changes,
        "errors": errors,
        "reload_required": reload_required,
    }
    return report, issued


def apply_report(doc, report, issued, keys_path, registry_path):
    ops = doc.get("ops") or []
    category = category_of(ops)
    change_id = str(doc.get("change_id") or "c_unknown")
    reg = sqlite3.connect(registry_path)
    try:
        if not report["ok"]:
            insert_audit(reg, doc, ops, "rejected", category, "[]")
            reg.commit()
            report["exit_code"] = 2
            report["reload_required"] = False
            return report, 2
        conn = sqlite3.connect(keys_path)
        try:
            for index, op in enumerate(ops):
                name = str(op.get("op") or "")
                if name == "agent.upsert":
                    conn.execute(
                        "INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES (?,?,?,?,?)"
                        " ON CONFLICT(id) DO UPDATE SET name=excluded.name, enabled=excluded.enabled,"
                        " kill_switch=excluded.kill_switch",
                        (
                            str(op.get("id") or ""),
                            str(op.get("tenant_id") or "t1"),
                            op.get("name"),
                            1 if op.get("enabled", True) else 0,
                            1 if op.get("kill_switch", False) else 0,
                        ),
                    )
                elif name == "agent.disable":
                    conn.execute("UPDATE agents SET enabled = 0 WHERE id = ?", (str(op.get("id") or ""),))
                elif name == "agent.enable":
                    conn.execute("UPDATE agents SET enabled = 1 WHERE id = ?", (str(op.get("id") or ""),))
                elif name == "key.create":
                    info = issued[index]
                    plaintext = "SENTINEL-PLAINTEXT-146-" + change_id[-10:]
                    digest = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
                    conn.execute(
                        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, created_at,"
                        " allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            info["id"],
                            info["tenant_id"],
                            digest,
                            1,
                            "agw-146-" + change_id[-6:],
                            now_iso(),
                            "[]",
                            None,
                            info["organization_id"],
                            None,
                            None,
                            info["agent_id"],
                            0,
                        ),
                    )
                    for change in report["changes"]:
                        if change["op"] == "key.create" and change["id"] == info["id"]:
                            change["secret"] = plaintext
                elif name == "quota.upsert":
                    reg.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros,"
                        " max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason,"
                        " updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(scope_kind, scope_id) DO UPDATE SET period=excluded.period,"
                        " max_amount_micros=excluded.max_amount_micros, max_tokens=excluded.max_tokens,"
                        " max_requests=excluded.max_requests, rpm=excluded.rpm, tpm=excluded.tpm,"
                        " concurrency=excluded.concurrency, limit_mode=excluded.limit_mode,"
                        " overage_action=excluded.overage_action, reason=excluded.reason,"
                        " updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                        (
                            str(op.get("scope_kind") or ""),
                            str(op.get("scope_id") or ""),
                            op.get("period") or "month",
                            op.get("max_amount_micros"),
                            op.get("max_tokens"),
                            op.get("max_requests"),
                            op.get("rpm"),
                            op.get("tpm"),
                            op.get("concurrency"),
                            op.get("limit_mode") or "soft",
                            op.get("overage_action") or "alert",
                            op.get("reason") or "",
                            doc.get("actor") or "admin",
                            now_iso(),
                        ),
                    )
            conn.commit()
        finally:
            conn.close()
        diffs = [{"op": change["op"], "id": change["id"], "diff": {}} for change in report["changes"]]
        insert_audit(reg, doc, ops, "applied", category, json.dumps(diffs, ensure_ascii=False))
        reg.commit()
        report["mode"] = "apply"
        report["exit_code"] = 0
        return report, 0
    finally:
        reg.close()


def main():
    config = load_config()
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    registry = argv[argv.index("--registry") + 1]
    keys = argv[argv.index("--keys") + 1] if "--keys" in argv else config["keys_path"]
    doc = json.load(sys.stdin)
    with open(config["calls"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    report, issued = plan_report(doc, keys, registry, plan_only)
    if plan_only:
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 2
    report, code = apply_report(doc, report, issued, keys, registry)
    sys.stdout.write(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
'''


class Agent146Base(PortalTestBase):
    """在 PortalTestBase 的临时库上铺 #146 的 Agent / 密钥 / 用量 / 审计夹具与网关桩。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc)
        self.today = self.now.date()
        root = Path(self.tmp.name)
        self.stub_config = root / "gateway-146-config.json"
        self.calls_path = root / "gateway-146-calls.jsonl"
        self.stub_path = root / "fake_gateway_146.py"
        self.stub_config.write_text(
            json.dumps({"calls": str(self.calls_path), "keys_path": str(self.keys)}),
            encoding="utf-8",
        )
        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.stub_config))),
            encoding="utf-8",
        )
        self.stub_path.chmod(0o755)
        self._reset_registry()
        self._reset_keys()
        self._reset_usage()
        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
        self.record_reload = mock.AsyncMock()
        self.extra_patches = [
            mock.patch.object(main, "GATEWAY_BIN", str(self.stub_path)),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.extra_patches:
            patcher.start()

    async def asyncTearDown(self) -> None:
        for patcher in reversed(self.extra_patches):
            patcher.stop()
        await super().asyncTearDown()

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _reset_registry(self) -> None:
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            DROP TABLE IF EXISTS admin_changes;
            DROP TABLE IF EXISTS quota_policies;
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, payload_sha256 TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL,
                actor TEXT, source_ip TEXT NOT NULL DEFAULT '', reason TEXT,
                ops_json TEXT NOT NULL DEFAULT '[]', result TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'config', scope TEXT,
                detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE quota_policies (
                scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month',
                max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER,
                rpm INTEGER, tpm INTEGER, concurrency INTEGER,
                limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert',
                reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id)
            );
            """
        )
        conn.commit()
        conn.close()

    def _reset_keys(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            f"""
            DROP TABLE IF EXISTS virtual_keys;
            DELETE FROM agents;
            DELETE FROM projects;
            DELETE FROM team_memberships;
            DELETE FROM teams;
            DELETE FROM organization_memberships;
            DELETE FROM users;
            DELETE FROM organizations;
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
                default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT,
                allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
                user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
                is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
            );
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部');
            INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部组织');
            INSERT INTO users VALUES ('u-a','t1','internal','alice','Alice','Alice',1,'active');
            INSERT INTO organization_memberships VALUES ('u-a','org-a','org_member',1);
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
            INSERT INTO team_memberships VALUES ('tm-a','u-a','admin',1);
            INSERT INTO projects VALUES ('p-a','t1','tm-a','proj-a','项目 A',NULL,1);
            INSERT INTO agents VALUES ('agent-on','t1','客服机器人-146',1,0);
            INSERT INTO agents VALUES ('agent-off','t1','停用机器人-146',0,0);
            INSERT INTO agents VALUES ('agent-iso','t1','隔离机器人-146',1,1);
            INSERT INTO agents VALUES ('agent-other','t1','其他机器人-146',1,0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at,
                note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
                VALUES ('k-on-1','t1','{HASH_SENTINEL}ON1',1,'{PREFIX_SENTINEL}ON1',NULL,'2026-12-01T00:00:00Z',
                '{NOTE_SENTINEL}ON1','[]',NULL,'org-a',NULL,NULL,'agent-on',0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at,
                note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
                VALUES ('k-on-2','t1','{HASH_SENTINEL}ON2',1,'{PREFIX_SENTINEL}ON2',NULL,'2026-12-01T00:00:00Z',
                '{NOTE_SENTINEL}ON2','[]',NULL,'org-a',NULL,NULL,'agent-on',0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at,
                note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
                VALUES ('k-on-off','t1','{HASH_SENTINEL}ONOFF',0,'{PREFIX_SENTINEL}ONOFF',NULL,'2026-12-01T00:00:00Z',
                '{NOTE_SENTINEL}ONOFF','[]',NULL,'org-a',NULL,NULL,'agent-on',0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at,
                note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
                VALUES ('k-off-1','t1','{HASH_SENTINEL}OFF1',1,'{PREFIX_SENTINEL}OFF1',NULL,'2026-12-01T00:00:00Z',
                '{NOTE_SENTINEL}OFF1','[]',NULL,'org-a',NULL,NULL,'agent-off',0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at,
                note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
                VALUES ('k-iso-1','t1','{HASH_SENTINEL}ISO1',1,'{PREFIX_SENTINEL}ISO1',NULL,'2026-12-01T00:00:00Z',
                '{NOTE_SENTINEL}ISO1','[]',NULL,'org-a',NULL,NULL,'agent-iso',0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at,
                note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
                VALUES ('k-other-1','t1','{HASH_SENTINEL}OTHER1',1,'{PREFIX_SENTINEL}OTHER1',NULL,'2026-12-01T00:00:00Z',
                '{NOTE_SENTINEL}OTHER1','[]',NULL,'org-a',NULL,NULL,'agent-other',0);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at,
                note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
                VALUES ('k-personal-1','t1','{HASH_SENTINEL}PERS1',1,'{PREFIX_SENTINEL}PERS1',NULL,'2026-12-01T00:00:00Z',
                '{NOTE_SENTINEL}PERS1','[]','u-a','org-a',NULL,NULL,NULL,0);
            """
        )
        conn.commit()
        conn.close()

    def _reset_usage(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            DROP TABLE IF EXISTS usage_daily;
            DROP TABLE IF EXISTS usage_events;
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT,
                user_id TEXT, team_id TEXT, agent_id TEXT,
                PRIMARY KEY(day, org_id, org_kind, project_id, application_id, virtual_key_id,
                            model, provider, endpoint_id, status_code)
            );
            CREATE TABLE usage_events (
                request_id TEXT PRIMARY KEY, ts TEXT, user_id TEXT, org_id TEXT, team_id TEXT,
                project_id TEXT, agent_id TEXT, model TEXT, status_code INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, virtual_key_id TEXT
            );
            """
        )
        today = self.today

        def day(offset: int) -> str:
            return (today - timedelta(days=offset)).isoformat()

        daily = [
            (day(0), "org-a", "internal", "", "", "k-on-1", "m-unpriced", "", "", 200, 3, 0, 0, 30, 15, 0, 0, day(0) + "T08:00:00Z", "", "", "agent-on"),
            (day(1), "org-a", "internal", "", "", "k-on-2", "m-unpriced", "", "", 200, 2, 0, 0, 10, 5, 0, 0, day(1) + "T08:00:00Z", "", "", "agent-on"),
            (day(6), "org-a", "internal", "", "", "k-on-1", "m-unpriced", "", "", 200, 1, 0, 0, 5, 5, 0, 0, day(6) + "T08:00:00Z", "", "", "agent-on"),
            (day(40), "org-a", "internal", "", "", "k-on-1", "m-unpriced", "", "", 200, 99, 0, 0, 990, 990, 0, 0, day(40) + "T08:00:00Z", "", "", "agent-on"),
            (day(0), "org-a", "internal", "", "", "k-other-1", "m-unpriced", "", "", 200, 7, 0, 0, 70, 70, 0, 0, day(0) + "T09:00:00Z", "", "", "agent-other"),
        ]
        conn.executemany(
            "INSERT INTO usage_daily VALUES (" + ",".join("?" * 21) + ")",
            daily,
        )
        # 「本月」口径随测试日期变化（月初只有当日行），按当前月份动态算期望
        month_prefix = self.today.strftime("%Y-%m")
        month_rows = [
            row for row in daily if row[0].startswith(month_prefix) and row[20] == "agent-on"
        ]
        month_calls = sum(row[10] for row in month_rows)
        month_tokens = sum(row[13] + row[14] for row in month_rows)
        self.expected_month_usage = {
            "requests": month_calls,
            "tokens": month_tokens,
            "spent_micros": 0,
            "unpriced_tokens": month_tokens,
        }
        iso = lambda seconds_ago: (self.now - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [
            ("req-146-agent-1", iso(60), "", "org-a", "", "", "agent-on", "m-unpriced", 200, 30, 15, "k-on-1"),
            ("req-146-agent-2", iso(120), "", "org-a", "", "", "agent-on", "m-unpriced", 200, 10, 5, "k-on-2"),
            ("req-146-other", iso(30), "", "org-a", "", "", "agent-other", "m-unpriced", 200, 7, 7, "k-other-1"),
        ]
        conn.executemany(
            "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            events,
        )
        conn.commit()
        conn.close()

    def _insert_change(
        self,
        change_id: str,
        *,
        ts: str | None = None,
        actor: str = "root",
        reason: str = "146 测试",
        ops: list[dict] | None = None,
        result: str = "applied",
        category: str = "permission",
        changes: list[dict] | None = None,
    ) -> None:
        items = ops or [{"op": "agent.upsert", "id": "agent-on", "name": "客服机器人-146"}]
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "INSERT OR REPLACE INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason,"
            " ops_json, result, category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                change_id,
                "hash-" + change_id,
                ts or (self.now - timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                actor,
                "127.0.0.1",
                reason,
                json.dumps(items, ensure_ascii=False),
                result,
                category,
                None,
                "",
                json.dumps(changes if changes is not None else [{"op": "agent.upsert", "id": "agent-on", "diff": {}}], ensure_ascii=False),
            ),
        )
        conn.commit()
        conn.close()

    def _seed_quota(
        self,
        kind: str,
        scope_id: str,
        *,
        max_requests: int | None = None,
        max_tokens: int | None = None,
        limit_mode: str = "hard",
        overage_action: str = "reject",
    ) -> None:
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "INSERT OR REPLACE INTO quota_policies (scope_kind, scope_id, period, max_amount_micros,"
            " max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason,"
            " updated_by, updated_at) VALUES (?,?,'month',NULL,?,?,NULL,NULL,NULL,?,?,'', 'test', ?)",
            (kind, scope_id, max_tokens, max_requests, limit_mode, overage_action,
             self.now.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
        conn.commit()
        conn.close()

    # ── 助手 ────────────────────────────────────────────────────────────────

    def _calls(self) -> list[dict]:
        if not self.calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _apply_calls(self) -> list[dict]:
        return [call for call in self._calls() if not call["plan"]]

    def _agents_snapshot(self) -> list[tuple]:
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute(
                "SELECT id, tenant_id, name, enabled, kill_switch FROM agents ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def _keys_snapshot(self) -> list[tuple]:
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute(
                "SELECT id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at, note,"
                " allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account"
                " FROM virtual_keys ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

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

    def _audit_text(self) -> str:
        return json.dumps(self._audit_rows(), ensure_ascii=False)

    def _doc_rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.registry)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _assert_redacted(self, text: str, label: str = "响应") -> None:
        for sentinel in (HASH_SENTINEL, PLAINTEXT_SENTINEL, PASSWORD_SENTINEL):
            self.assertNotIn(sentinel, text, f"{label}不得包含密钥/口令哨兵：{sentinel}")
        self.assertNotIn("key_hash", text, f"{label}不得包含 key_hash 字段")
        self.assertNotIn(PASSWORD, text, f"{label}不得包含口令")

    def _new_internal(self, login: str, role: str) -> str:
        return self.create_internal_account(login, role)

    async def _plan(self, ops: list[dict], *, reason: str = "146 测试", form: dict | None = None):
        body: dict = {"ops": ops, "reason": reason}
        if form is not None:
            body["form"] = form
        return await self.client.post("/api/change/plan", json=body)

    async def _apply(self, token: str, *, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    async def _reauth(self, token: str):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
        )

    async def _apply_with_reauth(self, token: str):
        reauthed = await self._reauth(token)
        self.assertEqual(reauthed.status_code, 200, reauthed.text)
        return await self._apply(token, proof=reauthed.json()["reauth_token"])


class AgentRegistry146Tests(Agent146Base):
    # ── AC-1：登记、编辑、停用、启用、隔离、恢复与权限 ─────────────────────

    async def test_ac1_chat_agent_forms_defaults_rules_and_duplicate_modify_semantics(self) -> None:
        self.use_account(self.root_id, "internal")
        # 新登记：默认启用、未隔离，字段可读
        fresh = chat_write.propose("agent_upsert", {"id": "agent-new"})
        self.assertTrue(fresh["ok"], fresh)
        self.assertEqual(fresh["op"], "agent.upsert")
        self.assertEqual(
            {k: fresh["prefill"][k] for k in ("id", "name", "enabled", "kill_switch")},
            {"id": "agent-new", "name": "", "enabled": True, "kill_switch": False},
        )
        self.assertEqual(
            {field["name"] for field in fresh["form"]["fields"]},
            {"id", "name", "enabled", "kill_switch"},
        )
        self.assertEqual(chat_write.validate_values("agent_upsert", fresh["prefill"]), [])

        # 已有行整行回填现状（重复编号按修改处理，不产生新行）
        on = chat_write.propose("agent_upsert", {"id": "agent-on"})
        self.assertTrue(on["ok"], on)
        self.assertEqual(
            {k: on["prefill"][k] for k in ("id", "name", "enabled", "kill_switch")},
            {"id": "agent-on", "name": "客服机器人-146", "enabled": True, "kill_switch": False},
        )
        off = chat_write.propose("agent_upsert", {"id": "agent-off"})
        self.assertEqual(
            (off["prefill"]["enabled"], off["prefill"]["kill_switch"]), (False, False)
        )
        iso = chat_write.propose("agent_upsert", {"id": "agent-iso"})
        self.assertEqual(
            (iso["prefill"]["enabled"], iso["prefill"]["kill_switch"]), (True, True)
        )

        # 编号与名称规则：小写字母/数字/-/_，最长 64；名称最长 64 字
        self.assertEqual(
            chat_write.validate_values(
                "agent_upsert", {"id": "a" * 64, "name": "名" * 64, "enabled": True, "kill_switch": False}
            ),
            [],
        )
        for bad_id in ("Bad-146", "a" * 65, "has space", "含中文", "a/b"):
            errors = chat_write.validate_values(
                "agent_upsert", {"id": bad_id, "name": "x", "enabled": True, "kill_switch": False}
            )
            self.assertTrue(any("Agent 编号" in item for item in errors), (bad_id, errors))
        long_name = chat_write.validate_values(
            "agent_upsert", {"id": "agent-ok", "name": "名" * 65, "enabled": True, "kill_switch": False}
        )
        self.assertTrue(any("名称" in item for item in long_name), long_name)

        # 停用/启用不存在 Agent：表单预填给可读拒绝
        for kind in ("agent_disable", "agent_enable"):
            missing = chat_write.propose(kind, {"id": "ghost-146"})
            self.assertFalse(missing["ok"], missing)
            self.assertIn("没有这个 Agent：ghost-146", missing["error"])
            empty = chat_write.propose(kind, {"id": ""})
            self.assertFalse(empty["ok"], empty)
            self.assertIn("要给 Agent 编号", empty["error"])
            existing = chat_write.propose(kind, {"id": "agent-on"})
            self.assertTrue(existing["ok"], existing)
            self.assertEqual(
                existing["op"], "agent.disable" if kind == "agent_disable" else "agent.enable"
            )
        # 两线同一动作映射
        for op in ("agent.upsert", "agent.disable", "agent.enable"):
            self.assertEqual(perm.action_for_op(op), "identity.write", op)

    async def test_ac1_page_plan_apply_agent_lifecycle_duplicate_edit_isolate_disable_enable_audit_redacted(self) -> None:
        self.use_account(self.root_id, "internal")
        audit_before = len(self._audit_rows())
        keys_before = self._keys_snapshot()
        agents_before = self._agents_snapshot()
        created_id = "agent-new146"
        op_create = {
            "op": "agent.upsert", "id": created_id, "name": "新机器人-146",
            "enabled": True, "kill_switch": False,
        }

        # 预览：默认启用未隔离，改前为空，不需要重载、无需二次验证；取消不落库
        planned = await self._plan([op_create], reason="登记新 Agent")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "计划响应")
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertIs(body["report"]["reload_required"], False)
        change = body["report"]["changes"][0]
        self.assertEqual((change["op"], change["id"]), ("agent.upsert", created_id))
        self.assertIsNone(change["before"])
        self.assertEqual(
            change["after"],
            {"id": created_id, "tenant_id": "t1", "name": "新机器人-146", "enabled": True, "kill_switch": False},
        )
        self.assertIs(body["reauth"]["required"], False)
        self.assertTrue(body["change_token"])
        # 取消：不调用 apply，库与审计零变化
        self.assertEqual(self._agents_snapshot(), agents_before)
        self.assertEqual(self._apply_calls(), [])
        self.assertEqual(len(self._audit_rows()), audit_before)

        # 应用：落库启用未隔离，审计可查无敏感信息，不需要重载
        applied = await self._apply(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        conn = sqlite3.connect(self.keys)
        row = conn.execute(
            "SELECT name, enabled, kill_switch FROM agents WHERE id = ?", (created_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, ("新机器人-146", 1, 0))
        self.assertEqual(self._keys_snapshot(), keys_before, "登记 Agent 不动任何密钥行")
        audit = self._audit_rows()
        self.assertEqual(len(audit), audit_before + 1)
        self.assertEqual((audit[-1]["category"], audit[-1]["result"]), ("permission", "applied"))
        self.assertIn("agent.upsert", audit[-1]["ops_json"])
        self.assertNotIn(HASH_SENTINEL, self._audit_text())
        self.assertNotIn(PLAINTEXT_SENTINEL, self._audit_text())
        self.gateway_reload.assert_not_awaited()

        # 重复编号提交按修改处理：改展示名，不产生重复行
        op_edit = {"op": "agent.upsert", "id": created_id, "name": "改名机器人-146",
                   "enabled": True, "kill_switch": False}
        edit_plan = await self._plan([op_edit], reason="改名")
        self.assertEqual(edit_plan.status_code, 200, edit_plan.text)
        edit_body = edit_plan.json()
        self.assertTrue(edit_body["report"]["ok"], edit_body)
        self.assertEqual(
            edit_body["report"]["changes"][0]["before"]["name"], "新机器人-146"
        )
        self.assertEqual(edit_body["report"]["changes"][0]["after"]["name"], "改名机器人-146")
        edit_apply = await self._apply(edit_body["change_token"])
        self.assertEqual(edit_apply.status_code, 200, edit_apply.text)
        conn = sqlite3.connect(self.keys)
        rows = conn.execute("SELECT id, name FROM agents ORDER BY id").fetchall()
        conn.close()
        self.assertEqual(sum(1 for item in rows if item[0] == created_id), 1, "重复编号不得新建重复行")
        self.assertIn((created_id, "改名机器人-146"), rows)

        # 隔离：只改 Agent 行，密钥行完全不变，不需要重载
        op_isolate = {"op": "agent.upsert", "id": created_id, "name": "改名机器人-146",
                      "enabled": True, "kill_switch": True}
        iso_plan = await self._plan([op_isolate], reason="隔离")
        iso_apply = await self._apply(iso_plan.json()["change_token"])
        self.assertEqual(iso_apply.status_code, 200, iso_apply.text)
        conn = sqlite3.connect(self.keys)
        row = conn.execute(
            "SELECT name, enabled, kill_switch FROM agents WHERE id = ?", (created_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, ("改名机器人-146", 1, 1))
        self.assertEqual(self._keys_snapshot(), keys_before, "隔离不得改写或删除密钥行")
        self.gateway_reload.assert_not_awaited()
        # 对话预填带出隔离现状，与页面一致
        prefill = chat_write.propose("agent_upsert", {"id": created_id})["prefill"]
        self.assertEqual((prefill["name"], prefill["enabled"], prefill["kill_switch"]), ("改名机器人-146", True, True))

        # 恢复隔离 → 停用 → 启用
        restore_plan = await self._plan(
            [{"op": "agent.upsert", "id": created_id, "name": "改名机器人-146",
              "enabled": True, "kill_switch": False}], reason="恢复隔离",
        )
        self.assertEqual((await self._apply(restore_plan.json()["change_token"])).status_code, 200)
        disable_plan = await self._plan([{"op": "agent.disable", "id": created_id}], reason="停用")
        self.assertEqual(disable_plan.status_code, 200, disable_plan.text)
        self.assertEqual(disable_plan.json()["report"]["changes"][0]["after"]["enabled"], False)
        self.assertEqual((await self._apply(disable_plan.json()["change_token"])).status_code, 200)
        conn = sqlite3.connect(self.keys)
        row = conn.execute(
            "SELECT enabled, kill_switch FROM agents WHERE id = ?", (created_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, (0, 0))
        enable_plan = await self._plan([{"op": "agent.enable", "id": created_id}], reason="启用")
        self.assertEqual(enable_plan.json()["report"]["changes"][0]["after"]["enabled"], True)
        self.assertEqual((await self._apply(enable_plan.json()["change_token"])).status_code, 200)
        conn = sqlite3.connect(self.keys)
        row = conn.execute(
            "SELECT enabled, kill_switch FROM agents WHERE id = ?", (created_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, (1, 0))
        self.assertEqual(self._keys_snapshot(), keys_before, "启停 Agent 不得改写或删除密钥行")
        self.gateway_reload.assert_not_awaited()

        # 对话线停用/启用预填与页面现状一致，操作名同一
        self.assertTrue(chat_write.propose("agent_disable", {"id": created_id})["ok"])
        self.assertEqual(chat_write.propose("agent_disable", {"id": created_id})["op"], "agent.disable")
        self.assertEqual(chat_write.propose("agent_enable", {"id": created_id})["op"], "agent.enable")

        # 对不存在 Agent 停用/启用：预览拒绝、零落库
        agents_before = self._agents_snapshot()
        audit_count = len(self._audit_rows())
        apply_count = len(self._apply_calls())
        for kind in ("agent.disable", "agent.enable"):
            missing = await self._plan([{"op": kind, "id": "ghost-146"}], reason="不存在")
            self.assertEqual(missing.status_code, 200, missing.text)
            body = missing.json()
            self.assertIs(body["report"]["ok"], False)
            self.assertEqual(body["exit_code"], 2)
            self.assertTrue(
                any("Agent 不存在：ghost-146" in item for item in body["report"]["errors"]),
                body["report"]["errors"],
            )
            self.assertIsNone(body["change_token"])
            self.assertEqual(self._agents_snapshot(), agents_before)
            self.assertEqual(len(self._audit_rows()), audit_count)
            self.assertEqual(len(self._apply_calls()), apply_count)
        self._assert_redacted(json.dumps(self._audit_rows(), ensure_ascii=False))

    async def test_ac1_invalid_id_long_name_rejected_at_preview_zero_write(self) -> None:
        self.use_account(self.root_id, "internal")
        agents_before = self._agents_snapshot()
        audit_before = len(self._audit_rows())
        apply_before = len(self._apply_calls())
        for bad_id in ("Bad146", "a" * 65, "has space", "含中文"):
            response = await self._plan(
                [{"op": "agent.upsert", "id": bad_id, "name": "ok", "enabled": True, "kill_switch": False}],
                reason="非法编号",
            )
            self.assertEqual(response.status_code, 422, (bad_id, response.text))
            body = response.json()
            self.assertEqual(body.get("error"), "form_validation_failed")
            self.assertIn("Agent 编号", str(body.get("detail") or ""))
            self.assertEqual(self._agents_snapshot(), agents_before)
            self.assertEqual(len(self._audit_rows()), audit_before)
            self.assertEqual(len(self._apply_calls()), apply_before)
        long_name = await self._plan(
            [{"op": "agent.upsert", "id": "agent-ok", "name": "名" * 65, "enabled": True, "kill_switch": False}],
            reason="超长名称",
        )
        self.assertEqual(long_name.status_code, 422, long_name.text)
        self.assertIn("名称", str(long_name.json().get("detail") or ""))
        self.assertEqual(self._agents_snapshot(), agents_before)
        # 64 字名称边界通过预览
        boundary = await self._plan(
            [{"op": "agent.upsert", "id": "agent-ok", "name": "名" * 64, "enabled": True, "kill_switch": False}],
            reason="边界",
        )
        self.assertEqual(boundary.status_code, 200, boundary.text)
        self.assertTrue(boundary.json()["report"]["ok"], boundary.json())
        self.assertEqual(self._agents_snapshot(), agents_before)
        # 不存在 Agent 的详情响应：404 agent_not_found（前端映射可读文案）
        missing = await self.client.get("/api/agents/agent-ok")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"error": "agent_not_found"})

    async def test_ac1_no_identity_write_accounts_rejected_zero_change(self) -> None:
        ops_account = self._new_internal("ops146", "ops")
        cost_account = self._new_internal("cost146", "cost_admin")
        readonly_account = self._new_internal("readonly146", "internal_readonly")
        member_account = self._new_internal("member146", "internal_member")
        self.add_membership(member_account, "org-a", "org_member")
        self.add_membership(self.ext_id, "org-a", "org_admin")

        agents_before = self._agents_snapshot()
        keys_before = self._keys_snapshot()
        audit_before = len(self._audit_rows())
        apply_before = len(self._apply_calls())
        cases = (
            (ops_account, "internal", "ops"),
            (cost_account, "internal", "cost_admin"),
            (readonly_account, "internal", "internal_readonly"),
            (member_account, "internal", "internal_member"),
            (self.ext_id, "external", "org_admin"),
        )
        for account_id, kind, role in cases:
            self.use_account(account_id, kind)
            for op in (
                {"op": "agent.upsert", "id": "agent-hack", "name": "x", "enabled": True, "kill_switch": False},
                {"op": "agent.disable", "id": "agent-on"},
                {"op": "agent.enable", "id": "agent-off"},
            ):
                denied = await self._plan([op], reason="无权限直写")
                self.assertEqual(denied.status_code, 403, (role, op, denied.text))
                body = denied.json()
                self.assertEqual(body.get("error"), "forbidden")
                self.assertEqual(body.get("action"), "identity.write")
            self.assertEqual(self._agents_snapshot(), agents_before, f"{role} 不得改动 Agent")
            self.assertEqual(self._keys_snapshot(), keys_before)
            self.assertEqual(len(self._audit_rows()), audit_before)
            self.assertEqual(len(self._apply_calls()), apply_before)
        # 对话写工具：无 identity.write 内部账号看不到、直接调用被拒
        write_tools = ("propose_agent_upsert", "propose_agent_disable", "propose_agent_enable")
        for role in ("ops", "cost_admin", "internal_readonly", "internal_member"):
            schemas = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            for name in write_tools:
                self.assertNotIn(name, schemas, (role, name))
                denied = chat_routes.run_tool(name, {"id": "agent-new"}, role=role)
                self.assertFalse(denied["ok"], (role, name))
                self.assertIn("权限", denied["error"])
        for role in ("org_admin", "org_member"):
            schemas = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            for name in write_tools:
                self.assertNotIn(name, schemas, (role, name))
        for kind, action in (
            ("agent_upsert", "identity.write"),
            ("agent_disable", "identity.write"),
            ("agent_enable", "identity.write"),
        ):
            self.assertEqual(perm.WRITE_KIND_ACTIONS[kind], action)

    # ── AC-2：隔离/停用失败关闭与恢复（管理面链路 + 文案/派生） ─────────────

    async def test_ac2_isolation_and_disable_leave_key_rows_unchanged_and_need_no_reload(self) -> None:
        self.use_account(self.root_id, "internal")
        keys_before = self._keys_snapshot()

        async def apply_agent_op(op: dict, reason: str) -> None:
            plan = await self._plan([op], reason=reason)
            self.assertEqual(plan.status_code, 200, plan.text)
            self.assertTrue(plan.json()["report"]["ok"], plan.json())
            applied = await self._apply(plan.json()["change_token"])
            self.assertEqual(applied.status_code, 200, applied.text)

        async def status_of(key_id: str) -> str:
            listed = await self.client.get("/api/keys?agent=agent-on")
            self.assertEqual(listed.status_code, 200, listed.text)
            rows = {row["id"]: row for row in listed.json()["keys"]}
            detail = await self.client.get("/api/keys/" + key_id)
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["key"]["status"], rows[key_id]["status"], "列表/详情同口径")
            return rows[key_id]["status"]

        # 隔离：名下全部密钥派生状态变为 agent_disabled；密钥行完全不变；不重载
        await apply_agent_op(
            {"op": "agent.upsert", "id": "agent-on", "name": "客服机器人-146", "enabled": True, "kill_switch": True},
            "隔离 Agent",
        )
        for key_id in ("k-on-1", "k-on-2"):
            self.assertEqual(await status_of(key_id), "agent_disabled")
        self.assertEqual(await status_of("k-on-off"), "revoked", "密钥自身未启用优先显示已吊销")
        self.assertEqual(self._keys_snapshot(), keys_before, "隔离不得改写或删除密钥归属/明文/状态行")
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

        listed_agents = await self.client.get("/api/agents")
        self.assertEqual(listed_agents.status_code, 200, listed_agents.text)
        rows = {row["id"]: row for row in listed_agents.json()["agents"]}
        self.assertEqual(
            set(rows["agent-on"]),
            {"id", "tenant_id", "name", "enabled", "kill_switch", "key_count", "enabled_key_count"},
            "Agent 列表返回字段不变",
        )
        self.assertEqual(
            (rows["agent-on"]["enabled"], rows["agent-on"]["kill_switch"],
             rows["agent-on"]["key_count"], rows["agent-on"]["enabled_key_count"]),
            (True, True, 3, 0),
            "#250：启用中只数 status==active（0）；隔离期间 k-on-1/k-on-2 为 agent_disabled，k-on-off 为 revoked",
        )

        # 详情接口不增字段；页面改读 /api/keys?agent= 派生展示（前端测试守卫）
        detail = await self.client.get("/api/agents/agent-on")
        self.assertEqual(detail.status_code, 200, detail.text)
        detail_body = detail.json()
        self.assertEqual(set(detail_body["agent"]), {"id", "tenant_id", "name", "enabled", "kill_switch"})
        detail_keys = {key["id"]: key for key in detail_body["keys"]}
        self.assertEqual(set(detail_keys), {"k-on-1", "k-on-2", "k-on-off"})
        for key in detail_body["keys"]:
            self.assertEqual(
                set(key),
                {"id", "subject_id", "enabled", "user_id", "organization_id", "team_id",
                 "project_id", "agent_id", "is_service_account", "status"},
                "#250：详情内嵌 keys 只新增只读 status",
            )
        # 隔离期间：自身启用且未停用的密钥派生为 agent_disabled；enabled=0 仍优先为 revoked
        # （设计判定顺序与网关 validate_chain：revoked/key_disabled 先于 agent_disabled）。
        for key_id in ("k-on-1", "k-on-2"):
            self.assertEqual(detail_keys[key_id]["status"], "agent_disabled", key_id)
            self.assertEqual(detail_keys[key_id]["status"], await status_of(key_id), key_id)
        self.assertEqual(detail_keys["k-on-off"]["status"], "revoked", "密钥自身未启用优先显示已吊销")
        self.assertEqual(detail_keys["k-on-off"]["status"], await status_of("k-on-off"))
        self._assert_redacted(detail.text, "Agent 详情响应")

        # 恢复隔离 → 下一次读取恢复 active；再停用 → agent_disabled；再启用 → active
        await apply_agent_op(
            {"op": "agent.upsert", "id": "agent-on", "name": "客服机器人-146", "enabled": True, "kill_switch": False},
            "恢复隔离",
        )
        for key_id in ("k-on-1", "k-on-2"):
            self.assertEqual(await status_of(key_id), "active")
        await apply_agent_op({"op": "agent.disable", "id": "agent-on"}, "停用 Agent")
        for key_id in ("k-on-1", "k-on-2"):
            self.assertEqual(await status_of(key_id), "agent_disabled")
        self.assertEqual(self._keys_snapshot(), keys_before, "停用不得改写或删除密钥行")
        await apply_agent_op({"op": "agent.enable", "id": "agent-on"}, "启用 Agent")
        for key_id in ("k-on-1", "k-on-2"):
            self.assertEqual(await status_of(key_id), "active")
        self.assertEqual(self._keys_snapshot(), keys_before)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

    async def test_ac2_key_status_text_agent_disabled_shared_label(self) -> None:
        self.use_account(self.root_id, "internal")
        self.assertEqual(chat_tools.STATUS_TEXT["agent_disabled"], "Agent 已停用或已隔离")
        result = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(result.get("ok"), result)
        rows = {row["id"]: row for row in result["keys"]}
        self.assertEqual(rows["k-iso-1"]["status"], "agent_disabled")
        self.assertEqual(rows["k-iso-1"]["status_text"], "Agent 已停用或已隔离")
        self.assertEqual(rows["k-off-1"]["status"], "agent_disabled")
        self.assertEqual(rows["k-off-1"]["status_text"], "Agent 已停用或已隔离")
        self.assertEqual(rows["k-on-1"]["status"], "active")
        self.assertEqual(rows["k-on-1"]["status_text"], "启用中")
        filtered = chat_tools.tool_list_keys({"status": "agent_disabled"}, self.ctx)
        self.assertEqual(
            {row["id"] for row in filtered["keys"]}, {"k-off-1", "k-iso-1"}
        )

    async def test_ac2_chat_list_agents_a2ui_available_count_derived_and_restored(self) -> None:
        self.use_account(self.root_id, "internal")
        result = chat_tools.tool_list_agents({})
        self.assertTrue(result.get("ok"), result)
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_agents", result, "p")
        self.assertEqual(diagnostics, [])
        table = blocks[0]
        self.assertEqual(table["title"], "Agent 清单")
        self.assertEqual(
            table["columns"],
            ["Agent", "名称", "状态", "隔离开关", "密钥数", "可用密钥数"],
            "A2UI list_agents 表列名按产品总监确认 8274775772 只改「可用密钥数」",
        )
        by_id = {row[0]: row for row in table["rows"]}
        self.assertEqual(by_id["agent-on"], ["agent-on", "客服机器人-146", "启用", "正常", "3", "2"])
        self.assertEqual(by_id["agent-off"], ["agent-off", "停用机器人-146", "停用", "正常", "1", "0"])
        self.assertEqual(by_id["agent-iso"], ["agent-iso", "隔离机器人-146", "启用", "隔离中", "1", "0"])
        self.assertEqual(by_id["agent-other"], ["agent-other", "其他机器人-146", "启用", "正常", "1", "1"])

        # 恢复：隔离解除后可用密钥数还原为 enabled_key_count
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE agents SET kill_switch = 0 WHERE id = 'agent-iso'")
        conn.commit()
        conn.close()
        recovered_blocks, recovered_diagnostics = chat_a2ui.blocks_for_tool(
            "list_agents", chat_tools.tool_list_agents({}), "p"
        )
        self.assertEqual(recovered_diagnostics, [])
        recovered = recovered_blocks[0]
        recovered_rows = {row[0]: row for row in recovered["rows"]}
        self.assertEqual(recovered_rows["agent-iso"][4:], ["1", "1"])
        self.assertEqual(recovered["columns"], table["columns"])

    async def test_ac2_chat_list_agents_contract_fields_tools_actions_errors_unchanged(self) -> None:
        self.use_account(self.root_id, "internal")
        result = chat_tools.tool_list_agents({})
        self.assertEqual(set(result), {"ok", "agents", "total"}, "返回结构不变，不新增字段")
        rows = {row["id"]: row for row in result["agents"]}
        for row in rows.values():
            self.assertEqual(
                set(row),
                {"id", "tenant_id", "name", "enabled", "kill_switch", "key_count", "enabled_key_count"},
                "Agent 行字段不变，不新增 status_text/available_key_count",
            )
        self.assertEqual(
            (rows["agent-on"]["key_count"], rows["agent-on"]["enabled_key_count"]), (3, 2)
        )
        self.assertEqual(
            rows["agent-iso"]["enabled_key_count"], 0,
            "#250：隔离 Agent 名下密钥均非 active，enabled_key_count 为 0（旧公式按 enabled 数 1）",
        )
        # 工具名、动作映射、错误格式不变
        self.assertEqual(perm.READ_TOOL_ACTIONS["list_agents"], "identity.read")
        self.assertTrue(chat_routes._tool_allowed("platform_admin", "list_agents", {}))
        self.assertTrue(chat_routes._tool_allowed("ops", "list_agents", {}))
        self.assertFalse(chat_routes._tool_allowed("internal_member", "list_agents", {}))
        dispatch = chat_routes.run_tool("list_agents", {}, role="platform_admin")
        self.assertEqual(set(dispatch), {"ok", "agents", "total"})
        self.assertTrue(chat_a2ui.validate_action_name("plan_agent_upsert"))
        self.assertTrue(chat_a2ui.validate_action_name("plan_agent_disable"))
        self.assertTrue(chat_a2ui.validate_action_name("plan_agent_enable"))
        self.assertTrue(chat_a2ui.validate_action_name("plan_key_create"))
        self.assertFalse(chat_a2ui.validate_action_name("agent_detail"))
        with mock.patch.object(main, "KEYS_DB", ""):
            missing = chat_tools.tool_list_agents({})
        self.assertEqual(missing, {"ok": False, "error": "管理面没有接身份库"})

    # ── AC-3：详情、估算、配额与权限边界 ───────────────────────────────────

    async def test_ac3_agent_detail_info_keys_usage_estimate_trend_quota_timeline_redacted(self) -> None:
        self.use_account(self.root_id, "internal")
        self._insert_change(
            "c-agent-146",
            ts=(self.now - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            reason="登记 Agent",
            ops=[{"op": "agent.upsert", "id": "agent-on", "name": "客服机器人-146"}],
            changes=[{"op": "agent.upsert", "id": "agent-on", "diff": {}}],
        )
        detail = await self.client.get("/api/agents/agent-on")
        self.assertEqual(detail.status_code, 200, detail.text)
        self._assert_redacted(detail.text, "Agent 详情响应")
        body = detail.json()
        self.assertEqual(
            body["agent"],
            {"id": "agent-on", "tenant_id": "t1", "name": "客服机器人-146", "enabled": True, "kill_switch": False},
        )
        keys = {key["id"]: key for key in body["keys"]}
        self.assertEqual(set(keys), {"k-on-1", "k-on-2", "k-on-off"})
        self.assertEqual(keys["k-on-1"]["enabled"], True)
        self.assertEqual(keys["k-on-off"]["enabled"], False)
        # 本月估算花费：未计价模型体现 unpriced_tokens，花费为 0（估算而非账单）
        self.assertEqual(body["usage"], self.expected_month_usage)
        # 近 7 天趋势：只含 7 天内、只含该 Agent
        trend = await self.client.get("/api/usage/aggregate?window_days=7&group_by=day&limit=7&agent=agent-on")
        self.assertEqual(trend.status_code, 200, trend.text)
        trend_body = trend.json()
        self.assertEqual(trend_body["totals"]["calls"], 6, trend_body)
        by_day = {row["group"]["day"]: row["calls"] for row in trend_body["rows"]}
        self.assertEqual(
            by_day,
            {
                (self.today - timedelta(days=6)).isoformat(): 1,
                (self.today - timedelta(days=1)).isoformat(): 2,
                self.today.isoformat(): 3,
            },
            "7 天趋势只含近 7 天、按日聚合，不含 40 天前与别的 Agent",
        )
        # 时间线：变更与用量来源、新到旧；用量只含本 Agent
        timeline = body["timeline"]
        self.assertEqual(
            {item["source"] for item in timeline}, {"change", "usage"}
        )
        timestamps = [str(item.get("ts") or "") for item in timeline]
        self.assertEqual(timestamps, sorted(timestamps, reverse=True), "时间线按时间倒序")
        change_ids = [item.get("change_id") for item in timeline if item["source"] == "change"]
        self.assertEqual(change_ids, ["c-agent-146"])
        usage_ids = [item.get("request_id") for item in timeline if item["source"] == "usage"]
        self.assertEqual(usage_ids, ["req-146-agent-1", "req-146-agent-2"])
        # 趋势/配额/时间线接口均无明文/哈希
        for response in (trend,):
            self._assert_redacted(response.text, "趋势响应")

    async def test_ac3_quota_write_cost_admin_agent_scope_audit_reload_and_hierarchy(self) -> None:
        cost_account = self._new_internal("cost146", "cost_admin")
        self.use_account(cost_account, "internal")
        # 成本管理员（quota.write，无 identity.write）可配置 Agent 配额
        self.assertEqual(perm.evaluate("cost_admin", "quota.write").allowed, True)
        self.assertEqual(perm.evaluate("cost_admin", "identity.write").allowed, False)
        audit_before = len(self._audit_rows())
        op_upsert = {
            "op": "quota.upsert", "scope_kind": "agent", "scope_id": "agent-on", "period": "month",
            "max_requests": 100, "limit_mode": "hard", "overage_action": "reject", "reason": "146 配额",
        }
        planned = await self._plan([op_upsert], reason="配置 Agent 配额")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "配额计划响应")
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertIs(body["report"]["reload_required"], True, "配额变更按既有链路需要重载")
        self.assertEqual(body["report"]["changes"][0]["id"], "agent/agent-on")
        self.assertIs(body["reauth"]["required"], True, "配额写入属敏感操作，需要二次验证")
        token = body["change_token"]
        self.assertTrue(token)
        # 缺二次验证被拒、零落库
        denied = await self._apply(token)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"], "reauth_required")
        self.assertEqual(self._doc_rows("SELECT * FROM quota_policies"), [])
        self.assertEqual(len(self._audit_rows()), audit_before)
        # 正确二次验证应用：写配额、记 quota 审计、按既有链路自动重载
        applied = await self._apply_with_reauth(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.gateway_reload.assert_awaited_once()
        self.record_reload.assert_awaited_once()
        rows = self._doc_rows(
            "SELECT scope_kind, scope_id, max_requests, limit_mode, overage_action, reason"
            " FROM quota_policies WHERE scope_kind='agent' AND scope_id='agent-on'"
        )
        self.assertEqual(rows, [("agent", "agent-on", 100, "hard", "reject", "146 配额")])
        audit = self._audit_rows()
        self.assertEqual(len(audit), audit_before + 1)
        self.assertEqual((audit[-1]["category"], audit[-1]["result"]), ("quota", "applied"))
        self.assertIn("quota.upsert", audit[-1]["ops_json"])
        self.assertNotIn(HASH_SENTINEL, self._audit_text())
        # 配额卡读取：Agent 作用域策略与用量（requests=6, tokens=70）一致
        quotas = await self.client.get("/api/quotas")
        self.assertEqual(quotas.status_code, 200, quotas.text)
        self._assert_redacted(quotas.text, "配额响应")
        policy = next(
            item for item in quotas.json()["policies"]
            if item["scope_kind"] == "agent" and item["scope_id"] == "agent-on"
        )
        self.assertEqual(policy["max_requests"], 100)
        self.assertEqual(policy["limit_mode"], "hard")
        self.assertEqual(policy["usage"], self.expected_month_usage)

        # 对象校验：不存在 / 停用 Agent 在预览拒绝
        missing = await self._plan(
            [{**op_upsert, "scope_id": "ghost-146"}], reason="不存在 Agent 配额"
        )
        self.assertEqual(missing.status_code, 422, missing.text)
        self.assertEqual(missing.json()["error"], "change_document_rejected")
        self.assertIn("配额对象 Agent 不存在：ghost-146", missing.json()["detail"])
        disabled = await self._plan(
            [{**op_upsert, "scope_id": "agent-off"}], reason="停用 Agent 配额"
        )
        self.assertEqual(disabled.status_code, 422, disabled.text)
        self.assertIn("配额对象 Agent 已停用：agent-off", disabled.json()["detail"])

        # 层级：Agent 上限不得低于已有下层密钥上限
        self._seed_quota("key", "k-on-1", max_requests=50)
        too_low = await self._plan(
            [{**op_upsert, "max_requests": 20}], reason="Agent 上限低于密钥"
        )
        self.assertEqual(too_low.status_code, 422, too_low.text)
        detail = str(too_low.json()["detail"])
        self.assertIn(
            "密钥 k-on-1 的 请求上限（50）超过了上级 agent agent-on（Agent agent-on） 的上限（20）",
            detail,
            "层级冲突按 #145 统一中文点名文案点名下层密钥、上级 Agent 与双方上限",
        )
        # 层级：密钥配额不得超过 Agent 层上限（当前已落库 agent-on max_requests=100）
        over_key = await self._plan(
            [{"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-on-1", "period": "month",
              "max_requests": 200, "limit_mode": "hard", "overage_action": "reject"}],
            reason="密钥超过 Agent 上限",
        )
        self.assertEqual(over_key.status_code, 422, over_key.text)
        over_detail = str(over_key.json()["detail"])
        self.assertIn(
            "密钥 k-on-1 的 请求上限（200）超过了上级 agent agent-on（Agent agent-on） 的上限（100）",
            over_detail,
            "密钥超 Agent 上限按 #145 统一中文点名文案点名双方",
        )

    async def test_ac3_role_visibility_bound_org_admin_empty_and_detail_not_found_no_leak(self) -> None:
        # 不受限角色可见列表与详情
        ops_account = self._new_internal("ops146b", "ops")
        readonly_account = self._new_internal("readonly146b", "internal_readonly")
        cost_account = self._new_internal("cost146b", "cost_admin")
        for account_id in (self.root_id, ops_account, readonly_account, cost_account):
            self.use_account(account_id, "internal")
            listing = await self.client.get("/api/agents")
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(
                {row["id"] for row in listing.json()["agents"]},
                {"agent-on", "agent-off", "agent-iso", "agent-other"},
            )
            self.assertEqual((await self.client.get("/api/agents/agent-on")).status_code, 200)
            self.assertNotIn(HASH_SENTINEL, listing.text)

        # 绑定组织角色：列表为空、详情 404，跨对象与不存在响应一致，不泄露存在性
        self.add_membership(self.ext_id, "org-a", "org_admin")
        member_account = self._new_internal("member146b", "internal_member")
        self.add_membership(member_account, "org-a", "org_member")
        for account_id, kind in ((self.ext_id, "external"), (member_account, "internal")):
            self.use_account(account_id, kind)
            listing = await self.client.get("/api/agents")
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(listing.json()["agents"], [])
            self.assertNotIn("客服机器人-146", listing.text)
            existing = await self.client.get("/api/agents/agent-on")
            missing = await self.client.get("/api/agents/ghost-146")
            self.assertEqual(existing.status_code, 404, existing.text)
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertEqual(existing.json(), {"error": "agent_not_found"})
            self.assertEqual(existing.json(), missing.json())
            self.assertNotIn("客服机器人-146", existing.text)
            self.assertNotIn("k-on-1", existing.text)

    # ── AC-4：Agent 归属签发约束、配额层级与权限边界 ───────────────────────

    async def test_ac4_key_create_agent_constraints_plaintext_once_audit_redacted(self) -> None:
        self.use_account(self.root_id, "internal")
        audit_before = len(self._audit_rows())
        keys_before = self._keys_snapshot()
        op_create = {"op": "key.create", "agent_id": "agent-on", "organization_id": "org-a"}

        planned = await self._plan([op_create], reason="签发 Agent 归属密钥")
        self.assertEqual(planned.status_code, 200, planned.text)
        self._assert_redacted(planned.text, "签发计划响应")
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertIs(body["report"]["reload_required"], False)
        change = body["report"]["changes"][0]
        self.assertEqual(change["op"], "key.create")
        self.assertTrue(change["id"].startswith("vk_"))
        self.assertIsNone(change["before"])
        self.assertEqual(change["after"]["agent_id"], "agent-on")
        self.assertEqual(change["after"]["organization_id"], "org-a")
        self.assertNotIn("secret", change)
        self.assertNotIn("secret", planned.text, "预览不返回明文")
        self.assertIs(body["reauth"]["required"], True)
        self.assertEqual(body["reauth"]["ops"], ["key.create"])
        token = body["change_token"]
        self.assertTrue(token)
        # 取消/缺二次验证不落库、不返回明文
        self.assertEqual(self._keys_snapshot(), keys_before)
        self.assertEqual(len(self._audit_rows()), audit_before)
        missing_reauth = await self._apply(token)
        self.assertEqual(missing_reauth.status_code, 403, missing_reauth.text)
        self.assertEqual(missing_reauth.json()["error"], "reauth_required")
        self.assertNotIn(PLAINTEXT_SENTINEL, missing_reauth.text)
        self.assertEqual(self._keys_snapshot(), keys_before)
        self.assertEqual(len(self._audit_rows()), audit_before)

        # 正确二次验证应用：明文只出现一次且仅顶层 secret；落库归属正确；审计无敏感信息
        applied = await self._apply_with_reauth(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        secret = applied_body.get("secret")
        self.assertTrue(isinstance(secret, str) and secret.startswith(PLAINTEXT_SENTINEL), applied.text)
        self.assertEqual(applied.text.count(secret), 1, "明文只在响应中出现一次")
        self.assertNotIn("secret", applied_body["report"]["changes"][0], "报告改动里不重复明文")
        key_id = change["id"]
        conn = sqlite3.connect(self.keys)
        row = conn.execute(
            "SELECT agent_id, organization_id, enabled, key_hash, user_id, is_service_account"
            " FROM virtual_keys WHERE id = ?", (key_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row[:3], ("agent-on", "org-a", 1))
        self.assertEqual(row[3], hashlib.sha256(secret.encode("utf-8")).hexdigest(), "库里只存哈希")
        self.assertEqual(row[4:], (None, 0))
        # 审计：分类 key、已应用、无明文/哈希；只新增一条审计
        audit = self._audit_rows()
        self.assertEqual(len(audit), audit_before + 1)
        self.assertEqual((audit[-1]["category"], audit[-1]["result"]), ("key", "applied"))
        self.assertIn("key.create", audit[-1]["ops_json"])
        audit_text = self._audit_text()
        self.assertNotIn(secret, audit_text, "审计不得出现明文")
        self.assertNotIn(row[3], audit_text, "审计不得出现哈希")
        self._assert_redacted(audit_text, "审计")
        # 再次提交同一令牌：422，不重复返回明文
        reused = await self._apply(token)
        self.assertEqual(reused.status_code, 422)
        self.assertEqual(reused.json()["error"], "change_token_used")
        self.assertNotIn(secret, reused.text)
        # 列表/详情/Agent 详情响应无明文与哈希，立刻可见为启用中（即时认证由既有网关黑盒用例守卫）
        listed_keys = await self.client.get("/api/keys?agent=agent-on")
        self.assertEqual(listed_keys.status_code, 200, listed_keys.text)
        listed = {item["id"]: item for item in listed_keys.json()["keys"]}
        self.assertIn(key_id, listed)
        self.assertEqual(listed[key_id]["status"], "active")
        self.assertEqual(listed[key_id]["agent_id"], "agent-on")
        detail_key = await self.client.get("/api/keys/" + key_id)
        self.assertEqual(detail_key.status_code, 200, detail_key.text)
        detail_agent = await self.client.get("/api/agents/agent-on")
        self.assertEqual(detail_agent.status_code, 200, detail_agent.text)
        for response_text in (listed_keys.text, detail_key.text, detail_agent.text):
            self.assertNotIn(secret, response_text)
            self.assertNotIn(row[3], response_text)
            self.assertNotIn(HASH_SENTINEL, response_text)
            self.assertNotIn("key_hash", response_text)

        # 停用/隔离/不存在 Agent：预览被拒并给原因、零落库、不返回明文
        keys_after = self._keys_snapshot()
        audit_after = len(self._audit_rows())
        apply_after = len(self._apply_calls())
        for agent_id, expected in (
            ("agent-off", "Agent 已停用或被隔离，不能签发密钥：agent-off"),
            ("agent-iso", "Agent 已停用或被隔离，不能签发密钥：agent-iso"),
            ("ghost-146", "Agent 不存在：ghost-146"),
        ):
            rejected = await self._plan(
                [{"op": "key.create", "agent_id": agent_id, "organization_id": "org-a"}],
                reason="不允许签发",
            )
            self.assertEqual(rejected.status_code, 200, rejected.text)
            body = rejected.json()
            self.assertIs(body["report"]["ok"], False)
            self.assertEqual(body["exit_code"], 2)
            self.assertTrue(
                any(expected in item for item in body["report"]["errors"]),
                (agent_id, body["report"]["errors"]),
            )
            self.assertIsNone(body["change_token"])
            self.assertNotIn(PLAINTEXT_SENTINEL, rejected.text)
            self.assertNotIn(HASH_SENTINEL, rejected.text)
            self.assertEqual(self._keys_snapshot(), keys_after)
            self.assertEqual(len(self._audit_rows()), audit_after)
            self.assertEqual(len(self._apply_calls()), apply_after)
        # 对话线：propose_key_create 保持手填平铺字段，不新增联动列表
        proposed = chat_routes.run_tool(
            "propose_key_create", {"agent_id": "agent-on", "organization_id": "org-a"},
            role="platform_admin",
        )
        self.assertTrue(proposed.get("ok"), proposed)
        agent_field = next(
            field for field in proposed["form"]["fields"] if field["name"] == "agent_id"
        )
        self.assertEqual(agent_field.get("value", "agent-on"), "agent-on")
        self.assertNotIn("options", agent_field, "对话 Agent 编号保持平铺手填，不注入已登记清单")
        self.assertNotIn("enum", agent_field)
        self.assertTrue(chat_a2ui.validate_action_name("plan_key_create"))
        self.assertNotIn("list_agent_options", {item["name"] for item in chat_tools.DECLARATIONS})

    async def test_ac4_bound_org_admin_keeps_issuing_agent_key_in_bound_org_not_tightened(self) -> None:
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        self.assertEqual(perm.evaluate("org_admin", "key.write", bound=True).allowed, True)
        self.assertEqual(perm.evaluate("org_admin", "identity.write", bound=True).allowed, False)
        op = {"op": "key.create", "agent_id": "agent-on", "organization_id": "org-a"}
        planned = await self._plan([op], reason="组织管理员签发 Agent 密钥")
        self.assertEqual(planned.status_code, 200, planned.text)
        self.assertTrue(planned.json()["report"]["ok"], planned.json())
        applied = await self._apply_with_reauth(planned.json()["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        key_id = planned.json()["report"]["changes"][0]["id"]
        conn = sqlite3.connect(self.keys)
        row = conn.execute(
            "SELECT agent_id, organization_id FROM virtual_keys WHERE id = ?", (key_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, ("agent-on", "org-a"), "绑定组织管理员按既有 key.write 可签发本组织 Agent 密钥")
        audit = self._audit_rows()
        self.assertEqual((audit[-1]["actor"], audit[-1]["category"]), (self.ext_id, "key"))

        # 跨组织仍被拒、零变化
        keys_after = self._keys_snapshot()
        audit_after = len(self._audit_rows())
        cross = await self._plan(
            [{**op, "organization_id": "org-b"}], reason="跨组织签发"
        )
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json()["error"], "forbidden")
        self.assertIn("不能签发到其他组织", str(cross.json().get("message") or cross.json().get("detail") or ""))
        self.assertEqual(self._keys_snapshot(), keys_after)
        self.assertEqual(len(self._audit_rows()), audit_after)
        # 绑定组织管理员仍无 Agent 管理写权限
        agent_write = await self._plan(
            [{"op": "agent.upsert", "id": "agent-on", "name": "x", "enabled": True, "kill_switch": False}],
            reason="组织管理员改 Agent",
        )
        self.assertEqual(agent_write.status_code, 403, agent_write.text)
        self.assertEqual(agent_write.json().get("action"), "identity.write")

    async def test_ac4_no_agent_or_key_write_accounts_no_entry_and_direct_submit_rejected(self) -> None:
        ops_account = self._new_internal("ops146c", "ops")
        cost_account = self._new_internal("cost146c", "cost_admin")
        readonly_account = self._new_internal("readonly146c", "internal_readonly")
        member_account = self._new_internal("member146c", "internal_member")
        self.add_membership(member_account, "org-a", "org_member")
        agents_before = self._agents_snapshot()
        keys_before = self._keys_snapshot()
        audit_before = len(self._audit_rows())
        apply_before = len(self._apply_calls())
        cases = (
            (ops_account, "ops"),
            (cost_account, "cost_admin"),
            (readonly_account, "internal_readonly"),
            (member_account, "internal_member"),
        )
        for account_id, role in cases:
            self.use_account(account_id, "internal")
            for op, action in (
                ({"op": "agent.upsert", "id": "agent-x", "name": "x", "enabled": True, "kill_switch": False}, "identity.write"),
                ({"op": "agent.disable", "id": "agent-on"}, "identity.write"),
                ({"op": "key.create", "agent_id": "agent-on", "organization_id": "org-a"}, "key.write"),
            ):
                denied = await self._plan([op], reason="无写权限")
                self.assertEqual(denied.status_code, 403, (role, op, denied.text))
                self.assertEqual(denied.json().get("error"), "forbidden")
                self.assertEqual(denied.json().get("action"), action, (role, op))
            self.assertEqual(self._agents_snapshot(), agents_before)
            self.assertEqual(self._keys_snapshot(), keys_before)
            self.assertEqual(len(self._audit_rows()), audit_before)
            self.assertEqual(len(self._apply_calls()), apply_before)
            schemas = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            for name in ("propose_key_create", "propose_agent_upsert", "propose_agent_disable", "propose_agent_enable"):
                self.assertNotIn(name, schemas, (role, name))
                denied_tool = chat_routes.run_tool(
                    name, {"agent_id": "agent-on", "organization_id": "org-a", "id": "agent-x"}, role=role
                )
                self.assertFalse(denied_tool["ok"], (role, name))
                self.assertIn("权限", denied_tool["error"])


if __name__ == "__main__":
    unittest.main()
