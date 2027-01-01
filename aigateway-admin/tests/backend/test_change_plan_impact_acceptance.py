"""议题 #73：生成变更计划并预估变更影响面（AC-1 至 AC-3 验收回归）。

覆盖：
- AC-1：页面线与对话线共用 /api/change/plan，只读计划给出改动列表、影响面与是否需要重载，
  两线结果一致；确认前不调用落库、不新增审计行、不改网关状态。
- AC-2：影响面不可用或缺项时不签发 change_token、不写计划表；直接/伪造 token 的 apply 返回
  422 且不落库；取消零变化；补齐条件后可签发并落库。
- AC-3：取消/过期/重复使用后 admin_changes 无新增行且网关状态不变；应用写入审计、重载失败与
  重试成功分别留痕；影响面 affected_orgs 进入变更文档并落到审计 scope；脱敏哨兵零命中，
  密钥明文只在 apply 首次成功响应顶层出现一次且不进审计。

测试用 GATEWAY_BIN 夹具按网关 admin apply 子进程契约读写临时登记库（admin_changes、settings、
endpoints）与计划/应用报告；真实网关审计与明文出口的既有 Rust 守卫见测试方案。
"""

from __future__ import annotations

import json
import sqlite3
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx
from fastapi.responses import JSONResponse

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore

PASSWORD = "StrongPassw0rd!"
def _today() -> str:
    """按调用时刻取当前 UTC 日期，避免模块加载时固化日期随跨日漂移。"""
    return datetime.now(timezone.utc).date().isoformat()

STUB_TEMPLATE = r'''#!/usr/bin/env python3
import copy
import json
import sqlite3
import sys

CONFIG_PATH = __CONFIG_PATH__


def substitute(value, change_id):
    if isinstance(value, dict):
        return {k: substitute(v, change_id) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, change_id) for v in value]
    if isinstance(value, str):
        return value.replace("__CHANGE_ID__", change_id)
    return value


def insert_audit(conn, row):
    conn.execute(
        "INSERT OR REPLACE INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip,"
        " reason, ops_json, result, category, scope, detail, changes_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        row,
    )


def main():
    config = json.loads(open(CONFIG_PATH, encoding="utf-8").read())
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    registry = argv[argv.index("--registry") + 1]
    doc = json.load(sys.stdin)
    with open(config["calls"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    change_id = doc.get("change_id") or "c_unknown"
    if plan_only:
        report = substitute(copy.deepcopy(config["plan_report"]), change_id)
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 0
    if doc.get("kind") == "reload":
        conn = sqlite3.connect(registry)
        try:
            insert_audit(conn, (
                change_id,
                "reload-hash-" + change_id,
                config.get("ts", "2026-12-31T00:00:00Z"),
                doc.get("actor") or "admin",
                doc.get("source_ip") or "",
                doc.get("reason") or "",
                "[]",
                doc.get("outcome") or "applied",
                "reload",
                None,
                doc.get("detail") or "",
                "[]",
            ))
            conn.commit()
        finally:
            conn.close()
        report = {
            "ok": True, "mode": "apply", "change_id": change_id, "replayed": False,
            "exit_code": 0, "changes": [], "errors": [], "reload_required": False,
        }
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 0
    report = substitute(copy.deepcopy(config["apply_report"]), change_id)
    report.setdefault("mode", "apply")
    report.setdefault("changes", [])
    report.setdefault("errors", [])
    report.setdefault("reload_required", False)
    report.setdefault("replayed", False)
    report.setdefault("exit_code", 0)
    report.setdefault("change_id", change_id)
    conn = sqlite3.connect(registry)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('gateway.last_applied_change', ?)",
            (change_id,),
        )
        for change in report.get("changes", []):
            if not isinstance(change, dict):
                continue
            if change.get("op") == "endpoint.upsert" and change.get("id"):
                after = change.get("after") or {}
                conn.execute(
                    "INSERT INTO endpoints (id, provider_id, model_name, enabled) VALUES (?,?,?,?)"
                    " ON CONFLICT(id) DO UPDATE SET provider_id=excluded.provider_id,"
                    " model_name=excluded.model_name, enabled=excluded.enabled",
                    (
                        change["id"],
                        after.get("provider_id") or "deepseek",
                        after.get("model_name") or "m-beta",
                        1 if after.get("enabled", True) else 0,
                    ),
                )
        affected = doc.get("affected_orgs")
        scope = ",".join(str(org) for org in affected) if isinstance(affected, list) else None
        changes_json = config.get("audit_changes_json")
        if changes_json is None:
            safe = [
                {"op": c.get("op"), "id": c.get("id"), "diff": {}}
                for c in report.get("changes", []) if isinstance(c, dict)
            ]
            changes_json = json.dumps(safe, ensure_ascii=False)
        insert_audit(conn, (
            change_id,
            "hash-" + change_id,
            config.get("ts", "2026-12-31T00:00:00Z"),
            doc.get("actor") or "admin",
            doc.get("source_ip") or "",
            doc.get("reason") or "",
            json.dumps(doc.get("ops") or [], ensure_ascii=False),
            "applied",
            config.get("category", "config"),
            scope,
            "",
            changes_json,
        ))
        conn.commit()
    finally:
        conn.close()
    sys.stdout.write(json.dumps(report, ensure_ascii=False))
    return int(config.get("apply_exit", 0))


if __name__ == "__main__":
    sys.exit(main())
'''


def _endpoint_change(model_before: str = "m-alpha", model_after: str = "m-beta") -> dict:
    return {
        "op": "endpoint.upsert",
        "id": "e1",
        "before": {"id": "e1", "provider_id": "deepseek", "model_name": model_before, "enabled": True},
        "after": {"id": "e1", "provider_id": "deepseek", "model_name": model_after, "enabled": True},
    }


ENDPOINT_OPS = [
    {
        "op": "endpoint.upsert",
        "id": "e1",
        "provider_id": "deepseek",
        "model_name": "m-beta",
        "native_format": "anthropic_messages",
        "upstream_model": "m-beta",
        "base_url": "https://api.example.com",
        "model_kind": "chat",
        "priority": 100,
        "enabled": True,
    }
]

ENDPOINT_FORM = {
    "kind": "endpoint_upsert",
    "values": {
        "id": "e1",
        "provider_id": "deepseek",
        "model_name": "m-beta",
        "native_format": "anthropic_messages",
        "upstream_model": "m-beta",
        "base_url": "https://api.example.com",
        "model_kind": "chat",
        "priority": "100",
        "enabled": True,
    },
}


class ChangePlanImpactAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.config_path = root / "gateway-config.json"
        self.calls_path = root / "gateway-calls.jsonl"
        self.stub_path = root / "fake_gateway.py"

        store = AuthStore(str(self.admin))
        store.initialize()
        perm = PermissionStore(self.admin)
        acc, inv = store.create_account("root", "internal", "Root", created_by="bootstrap")
        store.accept_invite(inv["token"], PASSWORD)
        self.root_id = acc["id"]
        perm.set_role(self.root_id, "platform_admin", updated_by="test")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT,"
            " source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT, scope TEXT, detail TEXT,"
            " changes_json TEXT);"
            "INSERT INTO settings VALUES ('usage.day_offset', '0');"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, enabled INTEGER,"
            " PRIMARY KEY (user_id, organization_id));"
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, enabled INTEGER);"
            "CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, enabled INTEGER,"
            " PRIMARY KEY (team_id, user_id));"
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, enabled INTEGER);"
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, enabled INTEGER, kill_switch INTEGER DEFAULT 0);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER,"
            " expires_at TEXT, key_prefix TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,"
            " agent_id TEXT, is_service_account INTEGER DEFAULT 0);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');"
            "INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部');"
            "INSERT INTO users VALUES ('sub-1','t1',1,'active');"
            "INSERT INTO organization_memberships VALUES ('sub-1','org-a',1);"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id)"
            " VALUES ('k1','t1','h1',1,NULL,'agw-one','sub-1','org-a');"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,"
            " virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER,"
            " failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,"
            " not_captured INTEGER, last_ts TEXT);"
        )
        today = _today()
        conn.executemany(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (today, "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "e1",
                 200, 3, 0, 0, 30, 15, 0, 0, f"{today}T08:00:00Z"),
                (today, "org-b", "external", "", "", "k2", "m-beta", "deepseek", "e2",
                 200, 2, 0, 0, 20, 10, 0, 0, f"{today}T09:00:00Z"),
            ],
        )
        conn.commit()
        conn.close()

        self.stub_path.write_text(STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.config_path))), encoding="utf-8")
        self.stub_path.chmod(0o755)
        self.config = {
            "registry": str(self.registry),
            "calls": str(self.calls_path),
            "ts": "2026-12-31T00:00:00Z",
            "plan_report": {
                "ok": True, "mode": "plan", "change_id": "__CHANGE_ID__", "replayed": False,
                "exit_code": 0, "changes": [_endpoint_change()], "errors": [], "reload_required": True,
            },
            "apply_report": {
                "ok": True, "mode": "apply", "change_id": "__CHANGE_ID__", "replayed": False,
                "exit_code": 0, "changes": [_endpoint_change()], "errors": [], "reload_required": True,
            },
        }
        self._write_config()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 2}
        )
        self.plans: dict = {}
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BIN", str(self.stub_path)),
            mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_plans", self.plans),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _write_config(self) -> None:
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")

    def _calls(self) -> list[dict]:
        if not self.calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _admin_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM admin_changes ORDER BY rowid").fetchall()]
        finally:
            conn.close()

    def _snapshot(self) -> tuple:
        conn = sqlite3.connect(self.registry)
        try:
            settings = conn.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
            endpoints = conn.execute("SELECT id, provider_id, model_name, enabled FROM endpoints ORDER BY id").fetchall()
            audit = conn.execute("SELECT change_id, result, category, scope, detail FROM admin_changes ORDER BY rowid").fetchall()
            return settings, endpoints, audit
        finally:
            conn.close()

    async def test_ac1_page_and_chat_plan_share_changes_impact_reload_without_writes(self):
        before = self._snapshot()
        page = await self.client.post(
            "/api/change/plan", json={"ops": ENDPOINT_OPS, "reason": "页面修改接入点"}
        )
        chat = await self.client.post(
            "/api/change/plan",
            json={"ops": ENDPOINT_OPS, "form": ENDPOINT_FORM, "reason": "对话修改接入点"},
        )
        for label, response in (("页面线", page), ("对话线", chat)):
            self.assertEqual(response.status_code, 200, f"{label}: {response.text}")
            body = response.json()
            self.assertTrue(body["report"]["ok"], label)
            self.assertTrue(body["report"]["changes"], f"{label} 改动列表不能为空")
            self.assertIsInstance(body["report"]["reload_required"], bool, label)
            self.assertTrue(body["impact"]["available"], label)
            self.assertEqual(sorted(body["impact"]["model_groups"]), ["m-alpha", "m-beta"], label)
            self.assertEqual(
                {org["org_id"] for org in body["impact"]["organizations"]},
                {"org-a", "org-b"},
                label,
            )
            self.assertTrue(body["change_token"], label)
            self.assertFalse(body["reauth"]["required"], label)
        page_body = page.json()
        chat_body = chat.json()
        self.assertEqual(page_body["report"]["changes"], chat_body["report"]["changes"], "两线改动列表一致")
        self.assertEqual(page_body["impact"], chat_body["impact"], "两线影响面一致")
        self.assertEqual(
            page_body["report"]["reload_required"], chat_body["report"]["reload_required"], "两线重载要求一致"
        )
        expected_orgs = [org["org_id"] for org in page_body["impact"]["organizations"]]
        for token in (page_body["change_token"], chat_body["change_token"]):
            self.assertEqual(self.plans[token]["doc"].get("affected_orgs"), expected_orgs)

        calls = self._calls()
        self.assertEqual(len(calls), 2, "两条线各只做一次预览")
        self.assertTrue(all(call["plan"] for call in calls), "确认前只允许只读 --plan 调用")
        self.assertEqual(self._admin_rows(), [], "确认前不得新增审计行")
        self.assertEqual(self._snapshot(), before, "确认前库与网关状态零变化")
        self.gateway_reload.assert_not_awaited()

    async def test_ac2_impact_unavailable_or_missing_items_block_until_ready_and_cancel_is_noop(self):
        before = self._snapshot()
        with mock.patch.object(main, "USAGE_DB", ""):
            blocked = await self.client.post(
                "/api/change/plan", json={"ops": ENDPOINT_OPS, "reason": "影响面不可用"}
            )
        self.assertEqual(blocked.status_code, 200, blocked.text)
        body = blocked.json()
        self.assertTrue(body["report"]["ok"])
        self.assertFalse(body["impact"]["available"])
        self.assertEqual(body["impact"]["reason"], "usage_db_not_configured")
        self.assertIsNone(body["change_token"], "影响面不可用时不得签发 change_token")
        self.assertEqual(self.plans, {}, "影响面不可用时不得写计划表")
        # 取消：不调用 apply，零变化
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._snapshot(), before)
        self.assertTrue(all(call["plan"] for call in self._calls()))

        missing_variants = (
            ("changes-empty", {"ok": True, "changes": [], "reload_required": True}, "改动列表为空"),
            (
                "reload-missing",
                {"ok": True, "changes": [_endpoint_change()]},
                "缺是否需要重载",
            ),
            (
                "reload-non-bool",
                {"ok": True, "changes": [_endpoint_change()], "reload_required": "yes"},
                "是否需要重载不是布尔",
            ),
        )
        for label, report, why in missing_variants:
            with self.subTest(label=label):
                self.plans.clear()
                self.config["plan_report"] = {"mode": "plan", **report}
                self._write_config()
                response = await self.client.post(
                    "/api/change/plan", json={"ops": ENDPOINT_OPS, "reason": why}
                )
                self.assertEqual(response.status_code, 200, response.text)
                payload = response.json()
                self.assertIsNone(payload["change_token"], f"{label} 不得签发 change_token")
                self.assertEqual(self.plans, {}, f"{label} 不得写计划表")
                self.assertEqual(self._admin_rows(), [])
                self.assertEqual(self._snapshot(), before)

        forged_cases = ({}, {"change_token": ""}, {"change_token": "forged-token-73"})
        for payload in forged_cases:
            with self.subTest(payload=payload):
                rejected = await self.client.post("/api/change/apply", json=payload)
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(rejected.json()["error"], "change_token_invalid")
        self.assertEqual([call for call in self._calls() if not call["plan"]], [], "伪造/空 token 不得触发落库")
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._snapshot(), before)

        # 补齐条件后（影响面可用）重新预览可签发并落库
        self.config["plan_report"] = {
            "ok": True, "mode": "plan", "change_id": "__CHANGE_ID__", "replayed": False,
            "exit_code": 0, "changes": [_endpoint_change()], "errors": [], "reload_required": True,
        }
        self._write_config()
        ready = await self.client.post("/api/change/plan", json={"ops": ENDPOINT_OPS, "reason": "补齐后预览"})
        self.assertEqual(ready.status_code, 200, ready.text)
        ready_body = ready.json()
        self.assertTrue(ready_body["impact"]["available"])
        token = ready_body["change_token"]
        self.assertTrue(token, "补齐条件后应签发 change_token")
        self.assertIn(token, self.plans)
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertNotIn(token, self.plans)
        rows = self._admin_rows()
        applied_rows = [row for row in rows if row["category"] == "config"]
        self.assertEqual(len(applied_rows), 1)
        self.assertEqual(applied_rows[0]["scope"], "org-a,org-b", "affected_orgs 随文档进入审计 scope")
        self.assertNotEqual(self._snapshot(), before)

    async def test_ac3_cancel_expire_and_reuse_leave_admin_changes_and_gateway_state_unchanged(self):
        self.config["plan_report"]["reload_required"] = False
        self.config["apply_report"]["reload_required"] = False
        self._write_config()
        before = self._snapshot()

        plan = await self.client.post("/api/change/plan", json={"ops": ENDPOINT_OPS, "reason": "取消与过期对照"})
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._snapshot(), before)
        # 取消：不调用 apply，零变化
        self.assertEqual([call for call in self._calls() if not call["plan"]], [])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._snapshot(), before)

        # 过期：apply 在落库前拒绝，不新增审计行，网关状态不变
        self.plans[token]["expires_at"] = time.time() - 60
        expired = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(expired.status_code, 422, expired.text)
        self.assertEqual(expired.json()["error"], "change_token_expired")
        self.assertNotIn(token, self.plans)
        self.assertEqual([call for call in self._calls() if not call["plan"]], [])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._snapshot(), before)

        # 首次成功应用：落库并产生一条变更审计；之后重复使用同一 token 不得再落库或改网关状态
        fresh = await self.client.post("/api/change/plan", json={"ops": ENDPOINT_OPS, "reason": "重复使用对照"})
        token2 = fresh.json()["change_token"]
        applied = await self.client.post("/api/change/apply", json={"change_token": token2})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        applied_id = applied.json()["change_id"]
        after_first = self._snapshot()
        rows_after_first = self._admin_rows()
        self.assertEqual(len(rows_after_first), 1)
        self.assertEqual(rows_after_first[0]["change_id"], applied_id)
        self.assertEqual(rows_after_first[0]["scope"], "org-a,org-b")
        non_plan_calls = [call for call in self._calls() if not call["plan"]]
        self.assertEqual(len(non_plan_calls), 1)

        reused = await self.client.post("/api/change/apply", json={"change_token": token2})
        self.assertEqual(reused.status_code, 422, reused.text)
        self.assertIn(reused.json()["error"], ("change_token_used", "change_token_invalid"))
        # 已用标记仍留在计划表的情形也拒绝
        self.plans["used-token-73"] = {
            "doc": {"change_id": "c_used", "actor": self.root_id, "reason": "重复使用", "source_ip": "127.0.0.1",
                    "ops": ENDPOINT_OPS},
            "expires_at": time.time() + 60,
            "used": True,
        }
        used = await self.client.post("/api/change/apply", json={"change_token": "used-token-73"})
        self.assertEqual(used.status_code, 422, used.text)
        self.assertEqual(used.json()["error"], "change_token_used")
        self.assertEqual(self._snapshot(), after_first, "重复使用后 admin_changes 与网关状态必须保持首次应用后的样子")
        self.assertEqual(len([call for call in self._calls() if not call["plan"]]), 1, "重复使用不得再次执行落库")

    async def test_ac3_apply_audit_scope_and_reload_failure_then_retry_success_trail(self):
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": False, "detail": "gateway_unreachable: ConnectError"}
        )
        with mock.patch.object(main, "_gateway_reload", new=self.gateway_reload):
            plan = await self.client.post(
                "/api/change/plan", json={"ops": ENDPOINT_OPS, "reason": "重载留痕"}
            )
            self.assertEqual(plan.status_code, 200, plan.text)
            plan_body = plan.json()
            token = plan_body["change_token"]
            expected_scope = ",".join(org["org_id"] for org in plan_body["impact"]["organizations"])
            self.assertEqual(expected_scope, "org-a,org-b")
            applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertEqual(
            applied_body["reload"], {"called": True, "ok": False, "detail": "gateway_unreachable: ConnectError"}
        )
        change_id = applied_body["change_id"]
        rows = self._admin_rows()
        config_rows = [row for row in rows if row["category"] == "config"]
        self.assertEqual(len(config_rows), 1)
        self.assertEqual(config_rows[0]["change_id"], change_id)
        self.assertEqual(config_rows[0]["actor"], self.root_id)
        self.assertEqual(config_rows[0]["reason"], "重载留痕")
        self.assertEqual(config_rows[0]["scope"], "org-a,org-b", "影响面 affected_orgs 进入审计 scope")
        self.assertEqual(config_rows[0]["result"], "applied")
        self.assertIn("endpoint.upsert", config_rows[0]["changes_json"])
        failed_reloads = [row for row in rows if row["category"] == "reload" and row["result"] == "failed"]
        self.assertEqual(len(failed_reloads), 1)
        self.assertIsNone(failed_reloads[0]["scope"])
        self.assertEqual(failed_reloads[0]["detail"], "网关不可达（ConnectError）")

        apply_call = next(call for call in self._calls() if not call["plan"] and not call["doc"].get("kind"))
        self.assertEqual(apply_call["doc"].get("affected_orgs"), ["org-a", "org-b"])

        success = JSONResponse(
            {
                "reloaded": True,
                "endpoint_count": 2,
                "content_hash": "abc",
                "loaded_at": "2026-12-31T00:00:00Z",
                "group_count": 1,
            }
        )
        # #235 统一确认层：重试重载需先预览取一次性确认令牌并带 X-Confirm-Token。
        preview = await self.client.post(
            "/api/confirm/preview", json={"kind": "reload", "target": "gateway"}
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        confirm_token = preview.json().get("confirm_token")
        self.assertTrue(confirm_token, "重试重载须先预览并取得一次性确认令牌")
        with mock.patch.object(main, "_forward", new=mock.AsyncMock(return_value=success)):
            retried = await self.client.post(
                "/api/gateway/reload", headers={"X-Confirm-Token": confirm_token}
            )
        self.assertEqual(retried.status_code, 200, retried.text)
        rows = self._admin_rows()
        reload_rows = [row for row in rows if row["category"] == "reload"]
        self.assertEqual([row["result"] for row in reload_rows], ["failed", "ok"])
        self.assertEqual(reload_rows[1]["detail"], "已加载 2 个接入点")
        self.assertEqual(reload_rows[1]["actor"], self.root_id)
        reload_calls = [call for call in self._calls() if call["doc"].get("kind") == "reload"]
        self.assertEqual([call["doc"]["outcome"] for call in reload_calls], ["failed", "ok"])

    async def test_ac3_key_plaintext_once_in_first_apply_response_and_never_in_plan_or_audit(self):
        plan_secret = "sk-plan-sentinel-73-should-redact"
        plan_plain = "plain-sentinel-73-plan"
        hash_sentinel = "hash-sentinel-73-plan"
        token_sentinel = "token-sentinel-73-plan"
        auth_sentinel = "authorization-sentinel-73-plan"
        apply_plain = "agw-tenant-73-" + "p" * 32
        self.config["plan_report"] = {
            "ok": True,
            "mode": "plan",
            "change_id": "__CHANGE_ID__",
            "replayed": False,
            "exit_code": 0,
            "changes": [
                {
                    "op": "key.create",
                    "id": "k-new",
                    "before": None,
                    "after": {
                        "key_prefix": "agw-new",
                        "user_id": "sub-1",
                        "organization_id": "org-a",
                        "secret": plan_secret,
                        "plaintext": plan_plain,
                        "key_hash": hash_sentinel,
                        "token": token_sentinel,
                        "authorization": auth_sentinel,
                    },
                }
            ],
            "errors": [],
            "reload_required": False,
        }
        self.config["apply_report"] = {
            "ok": True,
            "mode": "apply",
            "change_id": "__CHANGE_ID__",
            "replayed": False,
            "exit_code": 0,
            "changes": [
                {
                    "op": "key.create",
                    "id": "k-new",
                    "before": None,
                    "after": {
                        "key_prefix": "agw-new",
                        "user_id": "sub-1",
                        "organization_id": "org-a",
                        "plaintext": plan_plain,
                        "key_hash": hash_sentinel,
                        "token": token_sentinel,
                        "authorization": auth_sentinel,
                    },
                    "secret": apply_plain,
                }
            ],
            "errors": [],
            "reload_required": False,
        }
        self._write_config()
        ops = [{"op": "key.create", "id": "k-new", "user_id": "sub-1", "organization_id": "org-a"}]
        with self.assertLogs("agw.admin", level="INFO") as captured:
            plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "签发密钥"})
            self.assertEqual(plan.status_code, 200, plan.text)
            plan_body = plan.json()
            token = plan_body["change_token"]
            self.assertTrue(token)
            self.assertTrue(plan_body["reauth"]["required"], "签发密钥属于敏感操作")
            after = plan_body["report"]["changes"][0]["after"]
            for key in ("secret", "plaintext", "key_hash", "token", "authorization"):
                self.assertEqual(after[key], "[redacted]", key)
            for sentinel in (plan_secret, plan_plain, hash_sentinel, token_sentinel, auth_sentinel):
                self.assertNotIn(sentinel, plan.text, "计划响应不得含敏感哨兵")

            reauth = await self.client.post(
                "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
            )
            self.assertEqual(reauth.status_code, 200, reauth.text)
            self.assertNotIn(PASSWORD, reauth.text)
            proof = reauth.json()["reauth_token"]
            applied = await self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": proof}
            )
            self.assertEqual(applied.status_code, 200, applied.text)
            applied_body = applied.json()
            self.assertEqual(applied_body["secret"], apply_plain, "明文只在 apply 成功响应顶层交回")
            self.assertEqual(applied.text.count(apply_plain), 1, "明文在响应中恰好出现一次")
            report_change = applied_body["report"]["changes"][0]
            self.assertNotIn("secret", report_change)
            for key in ("plaintext", "key_hash", "token", "authorization"):
                self.assertEqual(report_change["after"][key], "[redacted]", key)
            for sentinel in (plan_secret, plan_plain, hash_sentinel, token_sentinel, auth_sentinel):
                self.assertNotIn(sentinel, applied.text)

            replay = await self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": proof}
            )
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertNotIn(apply_plain, replay.text)
        # 只发生过一次 apply 落库
        apply_calls = [call for call in self._calls() if not call["plan"]]
        self.assertEqual(len(apply_calls), 1)
        rows = self._admin_rows()
        self.assertEqual(len(rows), 1)
        for sentinel in (plan_secret, plan_plain, hash_sentinel, token_sentinel, auth_sentinel, apply_plain):
            self.assertNotIn(sentinel, json.dumps(rows, ensure_ascii=False), "审计不得含明文或敏感哨兵")
        logs = "\n".join(record.getMessage() for record in captured.records)
        for sentinel in (plan_secret, plan_plain, hash_sentinel, token_sentinel, auth_sentinel, apply_plain):
            self.assertNotIn(sentinel, logs, "日志不得含明文或敏感哨兵")


if __name__ == "__main__":
    unittest.main()
