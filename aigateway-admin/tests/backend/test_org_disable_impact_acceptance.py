"""议题 #200：停用组织前看到影响面、停用后立即失败关闭（管理面验收回归）。

覆盖：
- AC-1：组织影响面计数口径（主体数含已停用成员关系、密钥数含停用/到期/封禁/团队继承、
  启用中密钥数、近 30 天按 org_id 汇总）、页面与对话两线共用同一只读计划/确认卡/令牌；
  仅用量数据不可读时仍可确认、calls 为 null（不是 0）且取消/未确认零变化；
- AC-3：身份数据不可读（未配置/文件打不开/结构不匹配/影响面查询失败）时不签发确认令牌、
  无确认操作、页面与接口给出可读中文原因（不含内部标识与底层英文 stderr）、零变化；
- AC-4：无组织管理权限角色（只读/运维/成本/组织管理员/组织成员/内部成员）页面与对话工具
  不暴露停用入口，直接提交计划与应用均被拒且零变化；有权限账号可停用、审计可查。
- AC-2 真实网关端到端由 `gateway/tests/org_disable_fail_closed.rs` 覆盖；本文件只用按网关
  admin apply 子进程契约响应的夹具脚本（Mock）验证管理面链路，不连接真实网关或网络。
"""

from __future__ import annotations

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
from server.auth.store import AuthStore
from server.chat import routes as chat_routes
from server.usage import impact

PASSWORD = "StrongPassw0rd!"

ORG_ENABLE_OPS = [{"op": "org.disable", "id": "org-a"}]
ORG_CHAT_FORM = {"kind": "org_disable", "values": {"id": "org-a"}}

# 内部原因标识只用于服务端字段；不得原样出现在面向用户的拒绝原因里。
INTERNAL_REASON_CODES = (
    "keys_store_not_configured",
    "keys_store_unreadable",
    "usage_db_not_configured",
    "usage_db_unreadable",
    "registry_unreadable",
    "schema_mismatch",
)

STUB_TEMPLATE = r'''#!/usr/bin/env python3
import json
import pathlib
import sqlite3
import sys

CONFIG_PATH = __CONFIG_PATH__


def main():
    cfg = json.loads(pathlib.Path(CONFIG_PATH).read_text(encoding="utf-8"))
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    try:
        doc = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        doc = {}
    calls_path = pathlib.Path(cfg["calls"])
    with calls_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    mode = cfg.get("mode", "ok")
    change_id = doc.get("change_id") or "c_unknown"
    if mode == "not_configured":
        report = {
            "ok": False, "mode": "plan", "change_id": change_id, "replayed": False,
            "exit_code": 2, "changes": [], "errors": ["这份变更改的是身份库，必须用 --keys 指定身份库文件"],
            "reload_required": False,
        }
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 2
    if mode == "keys_open_failed":
        sys.stderr.write("cannot open keys store: unable to open database file: /tmp/agw-200-redacted\n")
        return 4
    if mode == "schema_mismatch":
        report = {
            "ok": False, "mode": "plan", "change_id": change_id, "replayed": False,
            "exit_code": 4, "changes": [],
            "errors": ["身份库结构与本二进制不匹配，已禁止写入（缺：users、agents.kill_switch）"],
            "reload_required": False, "write_blocked": "schema_mismatch",
        }
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 4
    org = cfg.get("org", "org-a")
    change = {
        "op": "org.disable", "id": org,
        "before": {"id": org, "enabled": True}, "after": {"id": org, "enabled": False},
    }
    report = {
        "ok": True, "mode": "plan" if plan_only else "apply", "change_id": change_id,
        "replayed": False, "exit_code": 0, "changes": [change], "errors": [],
        "reload_required": False,
    }
    if not plan_only:
        registry = argv[argv.index("--registry") + 1]
        affected = doc.get("affected_orgs")
        scope = ",".join(str(item) for item in affected) if isinstance(affected, list) else None
        conn = sqlite3.connect(registry)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip,"
                " reason, ops_json, result, category, scope, detail, changes_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id,
                    "hash-" + change_id,
                    cfg.get("ts", "2027-01-01T00:00:00Z"),
                    doc.get("actor") or "admin",
                    doc.get("source_ip") or "127.0.0.1",
                    doc.get("reason") or "",
                    json.dumps(doc.get("ops") or [], ensure_ascii=False),
                    "applied",
                    "permission",
                    scope,
                    "",
                    json.dumps([{"op": "org.disable", "id": org, "diff": {"enabled": [True, False]}}], ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    sys.stdout.write(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _utc_day(delta_days: int = 0) -> str:
    """相对当前 UTC 日期的日期串（测试不写死绝对日期，跨日/跨年不失效）。"""
    return (datetime.now(timezone.utc) + timedelta(days=delta_days)).date().isoformat()


def _iso_offset(seconds: int) -> str:
    """相对当前时刻的 RFC3339 秒级 UTC 时间。"""
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class OrgDisableImpactAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.broken_usage = root / "usage-broken.db"
        self.missing_keys = root / "missing-keys.db"
        self.broken_keys = root / "keys-broken.db"
        self.broken_keys.write_bytes(b"this is not a sqlite database")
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

        self._seed_keys_db()
        self._seed_usage_db()

        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.config_path))), encoding="utf-8"
        )
        self.stub_path.chmod(0o755)
        self.config = {"mode": "ok", "org": "org-a", "calls": str(self.calls_path)}
        self._write_config()

        self.plans: dict = {}
        self.current_role = "platform_admin"
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 1}
        )
        self.record_reload = mock.AsyncMock()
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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.current_role),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    # ── 夹具 ──────────────────────────────────────────────────────────────

    def _seed_keys_db(self) -> None:
        conn = sqlite3.connect(self.keys)
        # #544 C-6：组织目录入口做完整身份模型就绪检查（7 表 + virtual_keys 归属列），
        # 本精简夹具原先缺 users/organizations_memberships/teams/projects/agents 的必需展示列，
        # 补全列定义并同步显式列插入，保留「影响面计数与组织列表同口径」的验证语义。
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT, "
            "enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER,"
            " PRIMARY KEY (user_id, organization_id));"
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, "
            "team_alias TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER,"
            " PRIMARY KEY (team_id, user_id));"
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT, "
            "name TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER, "
            "kill_switch INTEGER DEFAULT 0);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER,"
            " expires_at TEXT, key_prefix TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,"
            " agent_id TEXT, is_service_account INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0);"
            "INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');"
            "INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部');"
            "INSERT INTO organizations VALUES ('org-off','t1','internal',0,'已停用');"
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('u1','t1','internal','u1','u1',1,'active');"
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('u2','t1','internal','u2','u2',0,'disabled');"
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
            "VALUES ('u3','t1','internal','u3','u3',1,'active');"
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
            "VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);"
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
            "VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1);"
            # 主体数按成员关系行去重，含已停用成员关系（u2 的 enabled=0 仍算）
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u1','org-a','org_member',1);"
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u2','org-a','org_member',0);"
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u3','org-a','org_member',1);"
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES ('u4','org-b','org_member',1);"
        )
        future = _iso_offset(30 * 86400)
        past = _iso_offset(-86400)
        rows = [
            # 组织 org-a：显式归属 + 团队继承；覆盖启用、到期、吊销、封禁、坏到期
            ("k-en", "t1", "h-en", 1, None, "agw-en", "u1", "org-a", None),
            ("k-future", "t1", "h-future", 1, future, "agw-fut", "u1", "org-a", None),
            ("k-expired", "t1", "h-expired", 1, past, "agw-exp", "u1", "org-a", None),
            ("k-revoked", "t1", "h-revoked", 0, None, "agw-rev", "u1", "org-a", None),
            ("k-bad-expiry", "t1", "h-bad", 1, "not-a-date", "agw-bad", "u1", "org-a", None),
            ("k-team", "t1", "h-team", 1, None, "agw-team", "u1", None, "tm-a"),
            ("k-team-expired", "t1", "h-team-exp", 1, past, "agw-teamexp", "u1", None, "tm-a"),
            # 其他组织对照
            ("k-other", "t1", "h-other", 1, None, "agw-other", "u4", "org-b", None),
            ("k-off", "t1", "h-off", 1, None, "agw-off", None, "org-off", None),
        ]
        for row in rows:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,"
                " user_id, organization_id, team_id) VALUES (?,?,?,?,?,?,?,?,?)",
                row,
            )
        # 封禁密钥：当前「启用中」口径只看 enabled=1 且组织启用且未过期，不区分封禁（本故事不改口径）
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,"
            " user_id, organization_id, blocked) VALUES ('k-blocked','t1','h-blocked',1,NULL,'agw-blk','u1','org-a',1)"
        )
        conn.commit()
        conn.close()

    def _seed_usage_db(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,"
            " virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER,"
            " failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,"
            " not_captured INTEGER, last_ts TEXT);"
        )
        def add(day: str, org: str, calls: int, key_id: str = "k-en") -> None:
            conn.execute(
                "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (day, org, "internal", "p1", "app1", key_id, "m-alpha", "deepseek", "e1",
                 200, calls, 0, 0, 1, 1, 0, 0, f"{day}T08:00:00Z"),
            )
        # 近 30 天窗口含今天与之前 29 天；today-30 落在窗口外
        add(_utc_day(0), "org-a", 5)
        add(_utc_day(-29), "org-a", 7)
        add(_utc_day(-30), "org-a", 100)
        add(_utc_day(0), "org-b", 2, "k-other")
        conn.commit()
        conn.close()
        self.broken_usage.write_bytes(b"not a sqlite database")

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

    def _apply_calls(self) -> list[dict]:
        return [call for call in self._calls() if not call["plan"]]

    def _admin_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM admin_changes ORDER BY rowid").fetchall()]
        finally:
            conn.close()

    def _keys_snapshot(self) -> tuple:
        conn = sqlite3.connect(self.keys)
        try:
            tables = ("organizations", "users", "organization_memberships", "teams",
                      "team_memberships", "projects", "agents", "virtual_keys")
            return tuple(
                (table, conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall())
                for table in tables
            )
        finally:
            conn.close()

    def _assert_readable_identity_reason(self, text: str, *, label: str) -> None:
        """身份数据不可读时面向用户的拒绝原因：可读中文、含语义、不含内部标识与底层英文 stderr。"""
        self.assertTrue(isinstance(text, str) and text.strip(), f"{label}: 拒绝原因不能为空")
        self.assertRegex(text, r"[\u4e00-\u9fff]", f"{label}: 拒绝原因必须是中文：{text}")
        for code in INTERNAL_REASON_CODES:
            self.assertNotIn(code, text, f"{label}: 不得向用户暴露内部标识 {code}：{text}")
        lowered = text.lower()
        for raw in ("cannot open keys store", "unable to open database file", "no such table"):
            self.assertNotIn(raw, lowered, f"{label}: 不得原样展示底层英文 stderr：{text}")
        self.assertRegex(
            text, r"身份(数据|库)|组织[^。；\n]{0,12}成员[^。；\n]{0,12}密钥",
            f"{label}: 必须说明无法读取组织/成员/密钥等身份数据：{text}",
        )
        self.assertIn("影响面", text, f"{label}: 必须说明影响面算不出来：{text}")
        self.assertRegex(
            text, r"算不出|无法计算|无法估算|算不了|不可用|没法",
            f"{label}: 必须说明影响面算不出来（语义）：{text}",
        )
        self.assertRegex(
            text, r"(不能|不可|无法|不允许|不给)[^。；\n]{0,10}确认",
            f"{label}: 必须说明不能确认：{text}",
        )
        self.assertIn("停用", text, f"{label}: 必须说明不能确认的是停用操作：{text}")
        self.assertRegex(
            text, r"文件|结构|路径|配置|GATEWAY_KEYS_SQLITE_PATH",
            f"{label}: 必须提示检查身份库文件或结构/配置：{text}",
        )

    # ── AC-1：影响面计数口径与两线共用计划/确认 ─────────────────────────────

    async def test_ac1_org_impact_counts_match_design_and_org_list(self):
        out = impact._estimate_impact({"changes": [{"op": "org.disable", "id": "org-a"}]})
        self.assertTrue(out["available"], out)
        self.assertEqual(out["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(out["window_days"], 30)
        # 主体数含已停用成员关系（u1、u2、u3）
        self.assertEqual(out["subjects"], 3, out)
        # 密钥数含已停用/到期/封禁/坏到期与团队归属行（显式或团队归属 org-a 共 8 把）
        self.assertEqual(out["keys"], 8, out)
        # #250：启用中密钥数=可见密钥中 status=="active"（k-en、k-future；k-team 缺团队成员关系、
        # k-expired 到期、k-bad-expiry 到期无效、k-revoked 吊销、k-blocked 封禁均不计入）
        self.assertEqual(out["enabled_keys"], 2, out)
        # 近 30 天调用数按 org_id 汇总，排除窗口外与其他组织
        self.assertEqual(out["calls"], 12, out)

        # 已停用组织的启用中密钥数为 0（组织启用条件），总密钥数仍统计
        off = impact._estimate_impact({"changes": [{"op": "org.disable", "id": "org-off"}]})
        self.assertTrue(off["available"], off)
        self.assertEqual(off["subjects"], 0, off)
        self.assertEqual(off["keys"], 1, off)
        self.assertEqual(off["enabled_keys"], 0, off)

        # 与组织列表 subject_count / key_count / enabled_key_count 同口径
        orgs = await self.client.get("/api/organizations")
        self.assertEqual(orgs.status_code, 200, orgs.text)
        rows = {row["id"]: row for row in orgs.json()["organizations"]}
        self.assertEqual(rows["org-a"]["subject_count"], out["subjects"])
        self.assertEqual(rows["org-a"]["key_count"], out["keys"])
        self.assertEqual(rows["org-a"]["enabled_key_count"], out["enabled_keys"])
        self.assertEqual(rows["org-off"]["enabled_key_count"], 0)

    async def test_ac1_two_line_plan_share_impact_confirm_token_without_writes(self):
        before = self._keys_snapshot()
        page = await self.client.post(
            "/api/change/plan", json={"ops": ORG_ENABLE_OPS, "reason": "页面停用组织"}
        )
        chat = await self.client.post(
            "/api/change/plan",
            json={"ops": ORG_ENABLE_OPS, "form": ORG_CHAT_FORM, "reason": "对话停用组织"},
        )
        for label, response in (("页面线", page), ("对话线", chat)):
            self.assertEqual(response.status_code, 200, f"{label}: {response.text}")
            body = response.json()
            self.assertTrue(body["report"]["ok"], label)
            self.assertEqual(body["report"]["changes"][0]["op"], "org.disable", label)
            self.assertIs(body["report"]["reload_required"], False, f"{label}: 停用组织不需要重载")
            self.assertTrue(body["impact"]["available"], label)
            self.assertEqual(body["impact"]["subjects"], 3, label)
            self.assertEqual(body["impact"]["keys"], 8, label)
            self.assertEqual(body["impact"]["enabled_keys"], 2, label)
            self.assertEqual(body["impact"]["calls"], 12, label)
            confirm = body["confirm"]
            self.assertTrue(confirm["confirmable"], f"{label}: {confirm}")
            self.assertEqual(confirm["missing"], [], label)
            self.assertIn("org.disable", confirm["what"], label)
            self.assertIn("不涉及（这份变更动的是身份库", confirm["model_groups"], label)
            self.assertIn("不需要重载", confirm["reload"], label)
            self.assertTrue(body["change_token"], f"{label}: 应签发一次性确认令牌")
            self.assertIn(body["change_token"], self.plans)
            self.assertEqual(self.plans[body["change_token"]]["doc"].get("affected_orgs"), ["org-a"])
            self.assertFalse(body["reauth"]["required"], f"{label}: 停用组织不是敏感操作")
        self.assertEqual(page.json()["impact"], chat.json()["impact"], "两线影响面一致")
        self.assertEqual(page.json()["confirm"], chat.json()["confirm"], "两线确认投影一致")
        self.assertEqual(page.json()["report"]["changes"], chat.json()["report"]["changes"], "两线改动一致")
        # 确认前（取消）零变化：只发生只读 --plan，不落库、不写审计、不改身份库
        calls = self._calls()
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call["plan"] for call in calls), "确认前只允许只读 --plan")
        self.assertEqual(self._apply_calls(), [])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

    async def test_ac1_ac3_usage_unavailable_still_confirmable_with_null_calls_and_zero_change_on_cancel(self):
        before = self._keys_snapshot()
        applied_token = None
        for label, usage_db in (
            ("未接用量库", ""),
            ("用量库读不了", str(self.broken_usage)),
        ):
            with self.subTest(usage=label):
                self.plans.clear()
                self.calls_path.unlink(missing_ok=True)
                rows_before = self._admin_rows()
                with mock.patch.object(main, "USAGE_DB", usage_db):
                    response = await self.client.post(
                        "/api/change/plan",
                        json={"ops": ORG_ENABLE_OPS, "reason": f"仅用量不可用：{label}"},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    body = response.json()
                    self.assertTrue(body["report"]["ok"], body)
                    self.assertTrue(body["impact"]["available"], f"{label}: 身份库可读时仍可确认")
                    self.assertIsNone(body["impact"]["calls"], f"{label}: 调用数取不到必须是 null 而不是 0")
                    self.assertNotEqual(body["impact"]["calls"], 0, f"{label}: 不得把未知调用数显示为 0")
                    self.assertEqual(body["impact"]["subjects"], 3, label)
                    self.assertEqual(body["impact"]["keys"], 8, label)
                    self.assertEqual(body["impact"]["enabled_keys"], 2, label)
                    confirm = body["confirm"]
                    self.assertTrue(confirm["confirmable"], f"{label}: {confirm}")
                    self.assertEqual(confirm["missing"], [], label)
                    self.assertIn("org.disable", confirm["what"], label)
                    self.assertIn("不需要重载", confirm["reload"], label)
                    token = body["change_token"]
                    self.assertTrue(token, f"{label}: 仅用量不可用不得阻断确认")
                    self.assertIn(token, self.plans)
                    # 未确认（取消）零变化：不调用 apply、无新增审计、身份库不变
                    self.assertTrue(all(call["plan"] for call in self._calls()))
                    self.assertEqual(self._apply_calls(), [])
                    self.assertEqual(self._admin_rows(), rows_before)
                    self.assertEqual(self._keys_snapshot(), before)
                    if label == "未接用量库":
                        applied_token = token
                        # 确认应用：走既有审批链落库并留下可查审计（夹具模拟网关写审计）
                        applied = await self.client.post("/api/change/apply", json={"change_token": token})
                        self.assertEqual(applied.status_code, 200, applied.text)
                        applied_body = applied.json()
                        self.assertEqual(applied_body["exit_code"], 0)
                        self.assertEqual(
                            applied_body["reload"], {"called": False, "ok": None, "detail": None},
                            "停用组织不触发网关重载",
                        )
                        self.assertNotIn(token, self.plans)
                        rows = self._admin_rows()
                        self.assertEqual(len(rows), len(rows_before) + 1, rows)
                        self.assertEqual(rows[-1]["category"], "permission")
                        self.assertEqual(rows[-1]["result"], "applied")
                        self.assertEqual(rows[-1]["scope"], "org-a", "影响面 affected_orgs 进审计 scope")
                        self.assertIn("org.disable", rows[-1]["ops_json"])
                        listed = await self.client.get("/api/changes?limit=5")
                        self.assertEqual(listed.status_code, 200, listed.text)
                        records = listed.json()["changes"]
                        record = next(item for item in records if item["change_id"] == applied_body["change_id"])
                        self.assertEqual(record["category"], "permission")
                        self.assertEqual(record["result"], "applied")
                        self.assertEqual(record["scope"], ["org-a"])
                        self.assertEqual([op.get("op") for op in record["ops"]], ["org.disable"])
                        self.assertEqual(record["reason"], "仅用量不可用：未接用量库")
                        self.gateway_reload.assert_not_awaited()
                        self.record_reload.assert_not_awaited()
        self.assertIsNotNone(applied_token)

    # ── AC-3：身份数据不可读时失败关闭、原因可读、零变化 ─────────────────────

    async def _plan_identity_case(self, *, keys_db: str, mode: str, label: str):
        self.config["mode"] = mode
        self._write_config()
        self.plans.clear()
        self.calls_path.unlink(missing_ok=True)
        with mock.patch.object(main, "KEYS_DB", keys_db):
            return await self.client.post(
                "/api/change/plan",
                json={"ops": ORG_ENABLE_OPS, "reason": f"身份数据不可读：{label}", "form": ORG_CHAT_FORM},
            )

    async def test_ac3_identity_store_not_configured_blocks_confirm_with_readable_reason(self):
        before = self._keys_snapshot()
        resp = await self._plan_identity_case(keys_db="", mode="not_configured", label="未配置")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["exit_code"], 2, "保留既有 exit_code")
        self.assertFalse(body["report"]["ok"])
        self.assertIsNone(body["change_token"], "不得签发确认令牌")
        self.assertEqual(self.plans, {}, "不得写入计划表")
        confirm = body["confirm"]
        self.assertFalse(confirm["confirmable"], confirm)
        self.assertTrue(confirm["missing"], "必须给出缺项/拒绝原因")
        self._assert_readable_identity_reason(
            "\n".join(confirm["missing"] + list(body["report"].get("errors") or [])), label="未配置"
        )
        self.assertEqual(self._apply_calls(), [])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)
        forged = await self.client.post("/api/change/apply", json={"change_token": "forged-200"})
        self.assertEqual(forged.status_code, 422, forged.text)
        self.assertEqual(forged.json()["error"], "change_token_invalid")
        self.assertEqual(self._apply_calls(), [])
        self.assertEqual(self._keys_snapshot(), before)

    async def test_ac3_identity_store_open_failure_blocks_confirm_with_readable_reason(self):
        before = self._keys_snapshot()
        resp = await self._plan_identity_case(
            keys_db=str(self.missing_keys), mode="keys_open_failed", label="文件打不开"
        )
        self.assertEqual(resp.status_code, 500, "保留既有 HTTP 状态码")
        body = resp.json()
        self.assertEqual(body["error"], "change_document_rejected", "保留既有 error 字段")
        self.assertEqual(body["exit_code"], 4, "保留既有 exit_code")
        self._assert_readable_identity_reason(body.get("detail") or "", label="文件打不开")
        self.assertIsNone(body.get("change_token"))
        self.assertEqual(self.plans, {})
        self.assertEqual(self._apply_calls(), [])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)

    async def test_ac3_identity_store_schema_mismatch_blocks_confirm_with_readable_reason(self):
        before = self._keys_snapshot()
        resp = await self._plan_identity_case(
            keys_db=str(self.broken_keys), mode="schema_mismatch", label="结构不匹配"
        )
        self.assertEqual(resp.status_code, 500, "保留既有 HTTP 状态码")
        body = resp.json()
        self.assertEqual(body["error"], "plan_failed", "保留既有 error 字段")
        self.assertEqual(body["exit_code"], 4, "保留既有 exit_code")
        self.assertEqual(body["write_blocked"], "schema_mismatch", "保留既有 write_blocked 字段")
        self.assertIn("report", body, "保留既有 report 字段")
        self.assertFalse(body["report"]["ok"])
        self._assert_readable_identity_reason(body.get("detail") or "", label="结构不匹配")
        self.assertIsNone(body.get("change_token"), "结构不匹配不得签发确认令牌")
        self.assertEqual(self.plans, {})
        self.assertEqual(self._apply_calls(), [])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)

    async def test_ac3_impact_query_failure_blocks_confirm_with_readable_reason(self):
        before = self._keys_snapshot()
        resp = await self._plan_identity_case(
            keys_db=str(self.broken_keys), mode="ok", label="影响面查询失败"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["report"]["ok"], "计划本身通过")
        self.assertFalse(body["impact"]["available"])
        self.assertEqual(body["impact"]["reason"], "keys_store_unreadable", "保留既有 reason 字段")
        self.assertIsNone(body["change_token"], "影响面不可用时不得签发确认令牌")
        self.assertEqual(self.plans, {})
        confirm = body["confirm"]
        self.assertFalse(confirm["confirmable"], confirm)
        self.assertEqual(confirm["model_groups"], "", confirm)
        self.assertTrue(confirm["missing"], confirm)
        self._assert_readable_identity_reason("\n".join(confirm["missing"]), label="影响面查询失败")
        self.assertEqual(self._apply_calls(), [])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)

    # ── AC-4：权限边界与零变化 ─────────────────────────────────────────────

    async def test_ac4_roles_without_identity_write_are_denied_on_plan_apply_and_chat_with_zero_change(self):
        before = self._keys_snapshot()
        denied_roles = (
            "internal_readonly",
            "ops",
            "cost_admin",
            "org_admin",
            "org_member",
            "internal_member",
        )
        self.calls_path.unlink(missing_ok=True)
        for role in denied_roles:
            with self.subTest(role=role):
                self.current_role = role
                self.plans.clear()
                response = await self.client.post(
                    "/api/change/plan", json={"ops": ORG_ENABLE_OPS, "reason": "越权停用"}
                )
                self.assertEqual(response.status_code, 403, f"{role}: {response.text}")
                body = response.json()
                self.assertEqual(body["error"], "forbidden", role)
                self.assertEqual(body["action"], "identity.write", role)
                self.assertEqual(self.plans, {}, role)
        self.assertEqual(self._calls(), [], "无权限计划不得调用网关二进制")
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)

        # 对话线：工具清单按动作过滤，直接调用 propose_org_disable 被拒且零变化
        for role in denied_roles:
            with self.subTest(chat_role=role):
                names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
                self.assertNotIn("propose_org_disable", names, f"{role}: 对话工具清单不得暴露停用组织")
                self.assertFalse(
                    chat_routes._tool_allowed(role, "propose_org_disable", {"id": "org-a"}),
                    f"{role}: 对话工具权限必须拒绝",
                )
                denied = chat_routes.run_tool(
                    "propose_org_disable", {"id": "org-a"}, role=role
                )
                self.assertFalse(denied["ok"], f"{role}: {denied}")
                self.assertIn("权限", denied["error"], f"{role}: {denied}")
        platform_names = {item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")}
        self.assertIn("propose_org_disable", platform_names, "有权限账号对话线有停用组织表单入口")
        proposed = chat_routes.run_tool("propose_org_disable", {"id": "org-a"}, role="platform_admin")
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(self.plans, {}, "对话出表单不得写计划表")
        self.assertEqual(self._calls(), [], "对话出表单不得调用落库")
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)

        # 有权限账号：可预览并签发令牌；角色被降权后直接提交 apply 被拒，令牌不消费、零变化
        self.current_role = "platform_admin"
        plan = await self.client.post(
            "/api/change/plan", json={"ops": ORG_ENABLE_OPS, "reason": "有权限停用"}
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        self.current_role = "internal_readonly"
        denied_apply = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(denied_apply.json()["error"], "forbidden")
        self.assertEqual(denied_apply.json()["action"], "identity.write")
        self.assertEqual(self._apply_calls(), [], "无权限 apply 不得执行落库")
        self.assertIn(token, self.plans, "被拒的 apply 不消费令牌")
        self.assertFalse(self.plans[token]["used"])
        self.assertEqual(self._admin_rows(), [])
        self.assertEqual(self._keys_snapshot(), before)

        # 恢复平台超管权限后可正常应用并留审计
        self.current_role = "platform_admin"
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertNotIn(token, self.plans)
        rows = self._admin_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["category"], "permission")
        self.assertEqual(json.loads(rows[0]["ops_json"]), ORG_ENABLE_OPS)
        self.assertNotIn(PASSWORD, json.dumps(rows, ensure_ascii=False))
        self.assertEqual(self._keys_snapshot(), before, "管理面夹具只写审计，不改身份库")


if __name__ == "__main__":
    unittest.main()
