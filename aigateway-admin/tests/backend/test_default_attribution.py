"""议题 #98：密钥默认归属（项目 / 应用 / 工具）的对话读展示、用量来源与两线权限证据。

覆盖：
- AC-1：对话 `list_keys` 返回默认项目 / 应用 / 工具（空为 null、缺列兼容），A2UI 密钥表在既有归属列之后
  末尾追加「默认归属」列并按「项目 X · 应用 Y · 工具 Z」或「—」展示；工具说明写明默认归属与回退语义。
- AC-2：对话 `usage_events` 与 A2UI 表暴露项目 / 应用 / 工具的归属来源（key→密钥、request→请求，空值「—」，
  来源为空不显示），工具说明写明返回归属来源；管理面事件查询的来源列契约由既有事件可观测用例承接。
- AC-3：带三类默认归属的 `key.create` 经共享 /api/change/plan → /api/change/apply 时，组织管理员范围、
  `key.write` 权限、敏感操作二次验证（缺 / 错 / 正确）与一次性明文口径保持成立且拒绝路径零变化。
- AC-4：对话预填在旧身份模型库失败关闭的断言见 test_chat_prefills.py；本文件不重复。

只改测试与夹具，不改产品运行代码。设计：docs/design/98-密钥默认归属绑定与请求回退.md。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools

PASSWORD = "StrongPassw0rd!"
SECRET_SENTINEL = "agw-tenant-98-" + "b" * 64
HASH_SENTINEL = "HASH-SENTINEL-98-"

DEFAULTS = ("default_project_id", "default_application_id", "default_tool_id")
SOURCES = ("project_source", "application_source", "tool_source")


def _keys_db(path: Path, *, with_default_columns: bool = True) -> None:
    """新身份模型身份库夹具：带或不带 virtual_keys.default_* 三列。"""
    conn = sqlite3.connect(path)
    default_ddl = (
        ", default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT"
        if with_default_columns
        else ""
    )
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
            enabled INTEGER NOT NULL{default_ddl},
            expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
            blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
        );
        """
    )
    conn.executescript(
        """
        INSERT INTO organizations VALUES ('o1','t1','internal',1,'研发部');
        INSERT INTO organizations VALUES ('o2','t1','internal',1,'外部合作方');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
            VALUES ('u1','t1','internal','alice','Alice',1,'active');
        INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1);
        INSERT INTO teams VALUES ('tm1','t1','o1','团队一','team-one','研发团队',1);
        INSERT INTO teams VALUES ('tm2','t1','o2','团队二',NULL,NULL,1);
        INSERT INTO team_memberships VALUES ('tm1','u1','admin',1);
        INSERT INTO projects VALUES ('p1','t1','tm1','proj-one','项目一','研发项目',1);
        INSERT INTO projects VALUES ('p2','t1','tm2','proj-two','项目二',NULL,1);
        INSERT INTO agents VALUES ('a1','t1','Agent 1',1,0);
        INSERT INTO dictionary_entries VALUES ('application','app1','t1','应用一',1);
        INSERT INTO dictionary_entries VALUES ('tool','tool1','t1','工具一',1);
        """
    )
    if with_default_columns:
        conn.executemany(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, created_at, "
            "default_project_id, default_application_id, default_tool_id, user_id, organization_id, "
            "team_id, project_id, is_service_account) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
            [
                (
                    "k-full", "t1", HASH_SENTINEL + "FULL", 1, "agw-full", "2026-12-01T00:00:00Z",
                    "p1", "app1", "tool1", "u1", "o1", "tm1", "p1",
                ),
                (
                    "k-partial", "t1", HASH_SENTINEL + "PARTIAL", 1, "agw-part", "2026-12-01T00:00:00Z",
                    "p1", None, "tool1", "u1", "o1", "tm1", "p1",
                ),
                (
                    "k-none", "t1", HASH_SENTINEL + "NONE", 1, "agw-none", "2026-12-01T00:00:00Z",
                    None, None, None, "u1", "o1", None, None,
                ),
            ],
        )
    else:
        conn.executemany(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, created_at, "
            "user_id, organization_id, is_service_account) VALUES (?,?,?,?,?,?,?,?,0)",
            [
                ("k-nocol", "t1", HASH_SENTINEL + "NOCOL", 1, "agw-nocol", "2026-12-01T00:00:00Z", "u1", "o1"),
            ],
        )
    conn.commit()
    conn.close()


class DefaultAttributionReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.keys = self.root / "keys.db"
        _keys_db(self.keys)
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.patch = mock.patch.object(main, "KEYS_DB", str(self.keys))
        self.patch.start()
        # #144 起共享查询要求显式会话上下文；本类只验证读取与 A2UI，按不受限内部角色桩。
        self.role_patch = mock.patch.object(
            main, "_role_of", side_effect=lambda account_id=None: "platform_admin"
        )
        self.role_patch.start()

    def tearDown(self) -> None:
        self.role_patch.stop()
        self.patch.stop()
        self.tmp.cleanup()

    def test_ac1_list_keys_returns_default_attribution_and_a2ui_default_column(self):
        result = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(result["ok"], result)
        rows = {row["id"]: row for row in result["keys"]}
        for key_id, row in rows.items():
            for field in DEFAULTS:
                self.assertIn(field, row, f"{key_id} 缺少 {field}")
        self.assertEqual(
            (rows["k-full"]["default_project_id"], rows["k-full"]["default_application_id"], rows["k-full"]["default_tool_id"]),
            ("p1", "app1", "tool1"),
        )
        self.assertIsNone(rows["k-partial"]["default_application_id"])
        self.assertEqual(rows["k-partial"]["default_tool_id"], "tool1")
        self.assertEqual(
            (rows["k-none"]["default_project_id"], rows["k-none"]["default_application_id"], rows["k-none"]["default_tool_id"]),
            (None, None, None),
        )
        self.assertNotIn(HASH_SENTINEL, json.dumps(result, ensure_ascii=False))

        blocks, diag = chat_a2ui.blocks_for_tool("list_keys", result, "p")
        self.assertEqual(diag, [])
        table = blocks[0]
        headers = table["columns"]
        self.assertIn("默认归属", headers, "对话密钥表应补「默认归属」列")
        # #247（C-1/C-12）：备注列终列后，默认归属仍排在其前（既有归属列之后）。
        self.assertEqual(headers[-2], "默认归属", "「默认归属」列应在既有归属列之后、备注列之前")
        self.assertEqual(headers[-1], "备注", "「备注」列为末列")
        for marker in ("密钥", "状态", "到期", "创建时间"):
            self.assertIn(marker, headers)
        if "归属类型" in headers:
            self.assertLess(headers.index("归属类型"), headers.index("默认归属"))
        default_index = headers.index("默认归属")
        # #247：密钥列合并别名后为「前缀…（别名）」/「前缀…」，按省略号前的前缀定位行。
        by_prefix = {str(row[0]).split("…", 1)[0]: row for row in table["rows"]}
        self.assertEqual(by_prefix["agw-full"][default_index], "项目 p1 · 应用 app1 · 工具 tool1")
        self.assertEqual(by_prefix["agw-none"][default_index], "—", "三项都没有时显示「—」")
        partial = by_prefix["agw-part"][default_index]
        self.assertIn("项目 p1", partial)
        self.assertIn("应用 —", partial)
        self.assertIn("工具 tool1", partial)
        self.assertNotIn(HASH_SENTINEL, json.dumps(blocks, ensure_ascii=False))

        summary = next(item["summary"] for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        self.assertIn("默认归属", summary, "工具说明应写明默认归属")
        self.assertIn("回退", summary, "工具说明应写明请求未声明归属时回退默认归属")

    def test_ac1_list_keys_returns_null_defaults_when_columns_missing(self):
        legacy = self.root / "legacy-defaults.db"
        _keys_db(legacy, with_default_columns=False)
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            result = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(result["ok"], result)
        row = result["keys"][0]
        for field in DEFAULTS:
            self.assertIn(field, row, f"缺列兼容时也要返回 {field}（空为 null）")
            self.assertIsNone(row[field], f"{field} 缺列为 null，不伪造默认值")
        blocks, diag = chat_a2ui.blocks_for_tool("list_keys", result, "p")
        self.assertEqual(diag, [])
        default_index = blocks[0]["columns"].index("默认归属")
        self.assertEqual(blocks[0]["rows"][0][default_index], "—")

    def test_ac2_usage_events_a2ui_shows_attribution_sources_and_tool_description(self):
        events = [
            {
                "request_id": "req-src", "ts": "2026-12-20T01:00:00Z", "org_id": "o1",
                "model": "m-alpha", "status_code": 200, "tokens_in": 10, "tokens_out": 5,
                "latency_ms": 12, "usage_state": "captured",
                "project_id": "p1", "project_source": "key",
                "application_id": "app1", "application_source": "request",
                "tool_id": None, "tool_source": None,
            },
            {
                "request_id": "req-empty", "ts": "2026-12-20T02:00:00Z", "org_id": "o2",
                "model": "m-beta", "status_code": 401, "tokens_in": None, "tokens_out": None,
                "latency_ms": 8, "usage_state": "not_captured",
                "project_id": None, "project_source": None,
                "application_id": None, "application_source": None,
                "tool_id": None, "tool_source": None,
            },
            {
                "request_id": "req-nosource", "ts": "2026-12-20T03:00:00Z", "org_id": "o1",
                "model": "m-alpha", "status_code": 200, "tokens_in": 1, "tokens_out": 2,
                "latency_ms": 3, "usage_state": "captured",
                "project_id": "p2", "project_source": None,
                "application_id": "app1", "application_source": None,
                "tool_id": "tool1", "tool_source": None,
            },
        ]
        result = {
            "ok": True,
            "events": events,
            "total": len(events),
            "failed": 0,
            "rejected": 1,
            "tokens_in": 11,
            "tokens_out": 7,
            "limit": 50,
            "offset": 0,
            "returned": len(events),
        }
        blocks, diag = chat_a2ui.blocks_for_tool("usage_events", result, "p")
        self.assertEqual(diag, [])
        table = next(block for block in blocks if block.get("component") == "Table")
        headers = table["columns"]
        self.assertIn("归属（来源）", headers, "对话用量事件表应新增「归属（来源）」列")
        column = headers.index("归属（来源）")
        rows = {row[1]: row for row in table["rows"]}
        src_cell = rows["req-src"][column]
        for expected in ("项目 p1", "密钥", "应用 app1", "请求", "工具 —"):
            self.assertIn(expected, src_cell, f"归属（来源）单元格：{src_cell}")
        self.assertNotIn("None", src_cell)
        self.assertNotIn("null", src_cell)
        empty_cell = rows["req-empty"][column]
        self.assertNotIn("None", empty_cell)
        self.assertNotIn("null", empty_cell)
        self.assertIn("—", empty_cell)
        self.assertNotIn("密钥", empty_cell)
        self.assertNotIn("请求", empty_cell)
        no_source_cell = rows["req-nosource"][column]
        self.assertIn("项目 p2", no_source_cell)
        self.assertIn("应用 app1", no_source_cell)
        self.assertIn("工具 tool1", no_source_cell)
        self.assertNotIn("密钥", no_source_cell, "来源为空不显示来源标签")
        self.assertNotIn("请求", no_source_cell)

        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        description = " ".join(
            str(declarations["usage_events"].get(key, "")) for key in ("summary", "description")
        )
        self.assertIn("来源", description, "usage_events 工具说明应写明返回归属来源")


class DefaultAttributionAdminFlowTests(unittest.IsolatedAsyncioTestCase):
    """AC-3：带三类默认归属的 key.create 走共享 plan/apply 的权限、范围、二次验证与零变化。"""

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
        root_acc, root_invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(root_invite["token"], PASSWORD)
        self.perm.set_role(root_acc["id"], "platform_admin", updated_by="test")
        self.root_id = root_acc["id"]
        ops_acc, ops_invite = self.store.create_account("opsuser", "internal", "Ops", created_by=self.root_id)
        self.store.accept_invite(ops_invite["token"], PASSWORD)
        self.perm.set_role(ops_acc["id"], "ops", updated_by="test")
        self.ops_id = ops_acc["id"]
        ext_acc, ext_invite = self.store.create_account("ext", "external", "外部", created_by=self.root_id)
        self.store.accept_invite(ext_invite["token"], PASSWORD)
        self.ext_id = ext_acc["id"]

        _keys_db(self.keys)
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO organization_memberships VALUES (?,'o1','org_admin',1)", (self.ext_id,)
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.registry)
        conn.executescript("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-98",
        }
        self.admin_calls: list[tuple[dict, bool]] = []

        async def fake_run_admin(doc: dict, plan_only: bool):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.admin_calls.append((snapshot, plan_only))
            if plan_only:
                op = (doc.get("ops") or [{}])[0]
                return (
                    0,
                    {
                        "ok": True,
                        "changes": [
                            {
                                "op": op.get("op"),
                                "id": "vk-new",
                                "after": {
                                    "project_id": op.get("project_id"),
                                    "application_id": op.get("application_id"),
                                    "tool_id": op.get("tool_id"),
                                },
                            }
                        ],
                        "reload_required": False,
                    },
                    None,
                    None,
                )
            return (
                0,
                {"ok": True, "changes": [{"op": "key.create", "id": "vk-new"}], "reload_required": False},
                None,
                SECRET_SENTINEL,
            )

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
            mock.patch.object(
                main, "_gateway_reload", new=mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
            ),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _role_of(self, account_id=None):
        if not account_id:
            return "platform_admin"
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
            return stored
        derived = bindings.derived_org_role(main, account_id)
        return derived if derived is not None else stored

    def _key_count(self) -> int:
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute("SELECT COUNT(*) FROM virtual_keys").fetchone()[0]
        finally:
            conn.close()

    def _ops(self, **overrides) -> list[dict]:
        op = {
            "op": "key.create",
            "user_id": "u1",
            "team_id": "tm1",
            "organization_id": "o1",
            "project_id": "p1",
            "application_id": "app1",
            "tool_id": "tool1",
        }
        op.update(overrides)
        return [op]

    async def test_ac3_org_admin_scope_and_write_permission_reject_without_change(self):
        before_count = self._key_count()
        self.ctx = {"account_id": self.ext_id, "login_name": "ext", "display_name": "外部", "kind": "external"}

        allowed = await self.client.post("/api/change/plan", json={"ops": self._ops(), "reason": "组织管理员签发"})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(len(self.admin_calls), 1)
        planned = self.admin_calls[-1][0]["ops"][0]
        self.assertEqual(planned["project_id"], "p1")
        self.assertEqual(planned["application_id"], "app1")
        self.assertEqual(planned["tool_id"], "tool1")
        main._plans.clear()

        for label, ops in (
            ("跨组织团队", self._ops(team_id="tm2", organization_id="o2", project_id="p2")),
            ("跨组织个人", self._ops(team_id=None, project_id=None, organization_id="o2")),
        ):
            denied = await self.client.post("/api/change/plan", json={"ops": ops, "reason": label})
            self.assertEqual(denied.status_code, 403, f"{label}: {denied.text}")
            self.assertEqual(denied.json().get("error"), "forbidden", label)
            self.assertEqual(len(self.admin_calls), 1, f"{label} 不应调用网关")

        self.ctx = {"account_id": self.ops_id, "login_name": "opsuser", "display_name": "Ops", "kind": "internal"}
        no_write = await self.client.post("/api/change/plan", json={"ops": self._ops(), "reason": "无权限"})
        self.assertEqual(no_write.status_code, 403, no_write.text)
        self.assertEqual(no_write.json().get("action"), "key.write")
        self.assertEqual(len(self.admin_calls), 1, "无 key.write 不得调用网关")
        self.assertEqual(self._key_count(), before_count, "拒绝场景零落库")

    async def test_ac3_reauth_missing_wrong_rejected_correct_succeeds_once(self):
        self.ctx["account_id"] = self.root_id
        planned = await self.client.post("/api/change/plan", json={"ops": self._ops(), "reason": "签发默认归属密钥"})
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"])
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["key.create"])
        token = body["change_token"]
        plan_calls = [call for call in self.admin_calls if call[1]]
        self.assertEqual(len(plan_calls), 1)

        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json().get("error"), "reauth_required")
        wrong = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": "forged-98"}
        )
        self.assertEqual(wrong.status_code, 403, wrong.text)
        self.assertEqual(wrong.json().get("error"), "reauth_invalid")
        self.assertEqual([call for call in self.admin_calls if not call[1]], [], "缺 / 错二次验证不得调用网关应用")
        self.assertNotIn(SECRET_SENTINEL, missing.text)
        self.assertNotIn(SECRET_SENTINEL, wrong.text)

        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            main.REAUTH_TTL_SECONDS,
        )
        applied = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body.get("exit_code"), 0)
        self.assertEqual(applied_body.get("secret"), SECRET_SENTINEL)
        self.assertEqual(applied.text.count(SECRET_SENTINEL), 1, "一次性明文只在首次成功应用出现一次")
        apply_calls = [call for call in self.admin_calls if not call[1]]
        self.assertEqual(len(apply_calls), 1)
        applied_op = apply_calls[0][0]["ops"][0]
        self.assertEqual(
            (applied_op["project_id"], applied_op["application_id"], applied_op["tool_id"]),
            ("p1", "app1", "tool1"),
            "应用文档保留三类默认归属",
        )
        reused = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(reused.status_code, 422)


if __name__ == "__main__":
    unittest.main()
