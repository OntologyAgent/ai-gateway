"""议题 #137：新建、编辑、停用与启用内部用户（管理面后端测试）。

测试方案：docs/test/137-内部用户启停.md。本文件只放测试与夹具，不改实现。
覆盖：
- AC-1/AC-3：对话与页面校验同口径（enabled 与 status 必须一致），矛盾组合拒绝且可读；
  旧矛盾行在预填时按 status 归一；类型/租户不可改；取消/预览零变化。
- AC-2：user.disable / user.enable 应用成功后同步关联登录账号（停用撤销会话；
  启用只恢复「最近一次状态变更事件为 account_disabled、method=identity_change、
  停用前 active」的账号；原本已停用/单独停用/待邀请/缺事件/读失败保持停用）。
- AC-4：老库缺身份模型表或密钥六归属列时对话预填与管理面计划写前拒绝并提示迁移；
  不存在用户被拒；无 user.write 直接提交计划/应用/表单校验/对话工具被拒零变化；
  敏感字段（口令哈希、密钥哈希、令牌）不出现在预填、表单、响应与认证审计里。
"""

from __future__ import annotations

import json
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import routes as chat_routes
from server.chat import write as chat_write
from server.chat.prefills import identity_prefills as identity_prefills
from server.system.change_routes import _sync_auth_account_status

PASSWORD = "StrongPassw0rd-137!"
KEY_HASH_SENTINEL = "SENTINEL-137-KEY-HASH"
PASSWORD_HASH_SENTINEL = "$argon2id$SENTINEL-137-PASSWORD-HASH"

IDENTITY_TABLES = (
    "users",
    "organization_memberships",
    "teams",
    "team_memberships",
    "projects",
    "agents",
)
KEY_OWNERSHIP_COLUMNS = (
    "user_id",
    "organization_id",
    "team_id",
    "project_id",
    "agent_id",
    "is_service_account",
)

_TABLE_DDL = {
    "organizations": [
        "id TEXT PRIMARY KEY",
        "tenant_id TEXT NOT NULL",
        "kind TEXT NOT NULL",
        "enabled INTEGER NOT NULL",
        "name TEXT",
    ],
    "users": [
        "id TEXT PRIMARY KEY",
        "tenant_id TEXT NOT NULL",
        "kind TEXT NOT NULL",
        "login_name TEXT",
        "display_name TEXT",
        "name TEXT",
        "password_hash TEXT",
        "enabled INTEGER NOT NULL",
        "status TEXT NOT NULL",
        "created_at TEXT",
        "updated_at TEXT",
    ],
    "organization_memberships": [
        "user_id TEXT NOT NULL",
        "organization_id TEXT NOT NULL",
        "user_role TEXT NOT NULL",
        "enabled INTEGER NOT NULL",
        "PRIMARY KEY (user_id, organization_id)",
    ],
    "teams": [
        "id TEXT PRIMARY KEY",
        "tenant_id TEXT NOT NULL",
        "organization_id TEXT",
        "name TEXT",
        "team_alias TEXT",
        "description TEXT",
        "enabled INTEGER NOT NULL",
    ],
    "team_memberships": [
        "team_id TEXT NOT NULL",
        "user_id TEXT NOT NULL",
        "role TEXT NOT NULL",
        "enabled INTEGER NOT NULL",
        "PRIMARY KEY (team_id, user_id)",
    ],
    "projects": [
        "id TEXT PRIMARY KEY",
        "tenant_id TEXT NOT NULL",
        "team_id TEXT",
        "project_alias TEXT",
        "name TEXT",
        "description TEXT",
        "enabled INTEGER NOT NULL",
    ],
    "agents": [
        "id TEXT PRIMARY KEY",
        "tenant_id TEXT NOT NULL",
        "name TEXT",
        "enabled INTEGER NOT NULL",
        "kill_switch INTEGER NOT NULL DEFAULT 0",
    ],
    "virtual_keys": [
        "id TEXT PRIMARY KEY",
        "tenant_id TEXT NOT NULL",
        "key_hash TEXT NOT NULL UNIQUE",
        "enabled INTEGER NOT NULL",
        "expires_at TEXT",
        "key_prefix TEXT",
        "created_at TEXT",
        "note TEXT",
        "allowed_models TEXT",
        "blocked INTEGER NOT NULL DEFAULT 0",
        "key_alias TEXT",
        "user_id TEXT",
        "organization_id TEXT",
        "team_id TEXT",
        "project_id TEXT",
        "agent_id TEXT",
        "is_service_account INTEGER NOT NULL DEFAULT 0",
        "metadata TEXT",
    ],
}


def _column_name(definition: str) -> str:
    return definition.split()[0]


def create_identity_db(
    path: Path,
    *,
    missing_table: str | None = None,
    missing_key_column: str | None = None,
    seed: bool = True,
    extra_users: list[dict] | None = None,
    extra_keys: list[dict] | None = None,
) -> None:
    """建一份最小但完整的身份模型夹具；按需漏掉一张表或 virtual_keys 的一列。"""
    conn = sqlite3.connect(path)
    try:
        for table, columns in _TABLE_DDL.items():
            if table == missing_table:
                continue
            cols = columns
            if table == "virtual_keys" and missing_key_column:
                cols = [item for item in columns if _column_name(item) != missing_key_column]
            conn.execute(f"CREATE TABLE {table} ({', '.join(cols)})")

        def present(table: str) -> set[str]:
            try:
                return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            except sqlite3.Error:
                return set()

        def insert(table: str, row: dict) -> None:
            cols = present(table)
            if not cols:
                return
            values = {key: value for key, value in row.items() if key in cols}
            if not values:
                return
            names = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(values.values()))

        if seed:
            insert(
                "organizations",
                {"id": "o1", "tenant_id": "t1", "kind": "internal", "enabled": 1, "name": "研发部"},
            )
            insert(
                "users",
                {
                    "id": "u1",
                    "tenant_id": "t1",
                    "kind": "internal",
                    "login_name": "alice",
                    "display_name": "Alice",
                    "name": "Alice",
                    "password_hash": PASSWORD_HASH_SENTINEL,
                    "enabled": 1,
                    "status": "active",
                },
            )
            insert(
                "users",
                {
                    "id": "u2",
                    "tenant_id": "t1",
                    "kind": "internal",
                    "login_name": "bob",
                    "display_name": "Bob",
                    "name": "Bob",
                    "password_hash": PASSWORD_HASH_SENTINEL,
                    "enabled": 0,
                    "status": "disabled",
                },
            )
            # 旧矛盾行：enabled 与 status 不一致，编辑时应按 status 归一
            for row_id, enabled, status, login in (
                ("u-contra-disabled", 1, "disabled", "contra-disabled"),
                ("u-contra-active", 0, "active", "contra-active"),
                ("u-contra-invited", 1, "invited", "contra-invited"),
            ):
                insert(
                    "users",
                    {
                        "id": row_id,
                        "tenant_id": "t1",
                        "kind": "internal",
                        "login_name": login,
                        "display_name": row_id,
                        "name": row_id,
                        "password_hash": PASSWORD_HASH_SENTINEL,
                        "enabled": enabled,
                        "status": status,
                    },
                )
            insert(
                "organization_memberships",
                {"user_id": "u1", "organization_id": "o1", "user_role": "org_member", "enabled": 1},
            )
            insert(
                "teams",
                {"id": "tm1", "tenant_id": "t1", "organization_id": "o1", "name": "团队一", "enabled": 1},
            )
            insert(
                "team_memberships",
                {"team_id": "tm1", "user_id": "u1", "role": "user", "enabled": 1},
            )
            insert(
                "projects",
                {"id": "p1", "tenant_id": "t1", "team_id": "tm1", "name": "项目一", "enabled": 1},
            )
            insert(
                "agents",
                {"id": "a1", "tenant_id": "t1", "name": "Agent 1", "enabled": 1, "kill_switch": 0},
            )
            for key_row in (
                {
                    "id": "k-u1-personal",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-personal",
                    "enabled": 1,
                    "user_id": "u1",
                    "organization_id": "o1",
                    "is_service_account": 0,
                },
                {
                    "id": "k-u1-team",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-team",
                    "enabled": 1,
                    "user_id": "u1",
                    "organization_id": "o1",
                    "team_id": "tm1",
                    "is_service_account": 0,
                },
                {
                    "id": "k-sa",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-sa",
                    "enabled": 1,
                    "team_id": "tm1",
                    "is_service_account": 1,
                },
                {
                    "id": "k-u2",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-other",
                    "enabled": 1,
                    "user_id": "u2",
                    "organization_id": "o1",
                    "is_service_account": 0,
                },
                {
                    "id": "k-u1-off",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-off",
                    "enabled": 0,
                    "user_id": "u1",
                    "organization_id": "o1",
                    "is_service_account": 0,
                },
            ):
                insert("virtual_keys", key_row)
            for account_id, enabled, status in (
                ("u-active", 1, "active"),
                ("u-invited", 0, "invited"),
                ("u-already", 0, "disabled"),
                ("u-individual", 0, "disabled"),
                ("u-noevent", 0, "disabled"),
                ("u-missing-event", 0, "disabled"),
                ("u-unreadable", 1, "active"),
            ):
                insert(
                    "users",
                    {
                        "id": account_id,
                        "tenant_id": "t1",
                        "kind": "internal",
                        "login_name": account_id,
                        "display_name": account_id,
                        "name": account_id,
                        "enabled": enabled,
                        "status": status,
                    },
                )
            for row in extra_users or []:
                insert("users", row)
            for row in extra_keys or []:
                insert("virtual_keys", row)
        conn.commit()
    finally:
        conn.close()


def _db_snapshot(path: Path) -> dict:
    conn = sqlite3.connect(path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        snapshot = {}
        for table in sorted(tables):
            rows = conn.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()
            snapshot[table] = rows
        return snapshot
    finally:
        conn.close()


def _assert_migration_hint(case: unittest.TestCase, text: str, missing: str) -> None:
    case.assertIn("admin migrate --keys", text)
    case.assertIn("身份库", text)
    if missing in KEY_OWNERSHIP_COLUMNS:
        case.assertTrue(
            "virtual_keys" in text or "归属" in text or missing in text,
            f"迁移提示应指出缺失的密钥归属列 {missing}：{text}",
        )
    else:
        case.assertIn(missing, text)


def _assert_contradiction_error(case: unittest.TestCase, message: str) -> None:
    case.assertIn("启用", message)
    case.assertIn("状态", message)


def _status_events(store: AuthStore, account_id: str) -> list[dict]:
    events = store.list_auth_events(limit=200, account_id=account_id)
    return [
        item
        for item in events
        if item.get("target_account_id") == account_id
        and item.get("event") in ("account_disabled", "account_enabled")
    ]


class UserFormValidationAndPrefillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.keys = self.root / "keys.db"
        create_identity_db(self.keys)
        self.patches = [mock.patch.object(main, "KEYS_DB", str(self.keys))]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    # ─── AC-1 / AC-3 启停口径唯一规则 ─────────────────────────────────────

    def test_user_upsert_validation_rejects_contradictory_enabled_and_status(self):
        consistent = (
            {"id": "u1", "kind": "internal", "status": "active", "enabled": "true"},
            {"id": "u1", "kind": "internal", "status": "invited", "enabled": "false"},
            {"id": "u1", "kind": "internal", "status": "disabled", "enabled": "false"},
        )
        for values in consistent:
            with self.subTest(consistent=values):
                self.assertEqual(chat_write.validate_values("user_upsert", values), [])

        contradictory = (
            {"id": "u1", "kind": "internal", "status": "disabled", "enabled": "true"},
            {"id": "u1", "kind": "internal", "status": "active", "enabled": "false"},
            {"id": "u1", "kind": "internal", "status": "invited", "enabled": "true"},
            # 原生布尔与缺省字段与网关默认值（enabled=true / status=active）同口径
            {"id": "u1", "kind": "internal", "status": "disabled", "enabled": True},
            {"id": "u1", "kind": "internal", "status": "disabled"},
            {"id": "u1", "kind": "internal", "enabled": False},
        )
        for values in contradictory:
            with self.subTest(contradictory=values):
                errors = chat_write.validate_values("user_upsert", values)
                self.assertTrue(errors, values)
                _assert_contradiction_error(self, "；".join(errors))

    def test_user_upsert_prefill_normalizes_old_contradictory_rows_by_status(self):
        cases = (
            ("u-contra-disabled", "disabled", False),
            ("u-contra-active", "active", True),
            ("u-contra-invited", "invited", False),
        )
        for user_id, status, expected_enabled in cases:
            with self.subTest(user_id=user_id):
                proposed = chat_write.propose("user_upsert", {"id": user_id})
                self.assertTrue(proposed["ok"], proposed)
                prefill = proposed["prefill"]
                self.assertEqual(prefill["status"], status)
                self.assertEqual(prefill["enabled"], expected_enabled, "enabled 必须按 status 归一")
                enabled_field = next(
                    field for field in proposed["form"]["fields"] if field["name"] == "enabled"
                )
                self.assertEqual(enabled_field["value"], "true" if expected_enabled else "false")
                self.assertEqual(chat_write.validate_values("user_upsert", prefill), [])
                # 对话不产生类型/租户修改：已有行的类型取库现状，表单不含 tenant_id
                self.assertEqual(prefill["kind"], "internal")
                self.assertNotIn("tenant_id", prefill)
                self.assertNotIn("tenant_id", [field["name"] for field in proposed["form"]["fields"]])

        # 已有行不接受通过参数改类型（按库现状回填），租户字段不存在
        existing = chat_write.propose("user_upsert", {"id": "u1", "kind": "external"})
        self.assertTrue(existing["ok"], existing)
        self.assertEqual(existing["prefill"]["kind"], "internal")
        self.assertNotIn("tenant_id", existing["prefill"])

        # 新建默认 active / 启用
        fresh = chat_write.propose("user_upsert", {"id": "u-new"})
        self.assertTrue(fresh["ok"], fresh)
        self.assertEqual((fresh["prefill"]["status"], fresh["prefill"]["enabled"]), ("active", True))

    def test_user_prefill_and_form_do_not_leak_sensitive_columns(self):
        before = _db_snapshot(self.keys)
        for kind, args in (
            ("user_upsert", {"id": "u1"}),
            ("user_disable", {"id": "u1"}),
            ("user_enable", {"id": "u2"}),
            ("user_upsert", {"id": "u-new"}),
        ):
            proposed = chat_write.propose(kind, args)
            self.assertTrue(proposed["ok"], (kind, proposed))
            dumped = json.dumps(proposed, ensure_ascii=False)
            self.assertNotIn(PASSWORD_HASH_SENTINEL, dumped)
            self.assertNotIn(KEY_HASH_SENTINEL, dumped)
            self.assertNotIn("password_hash", dumped)
            self.assertNotIn("key_hash", dumped)
        self.assertEqual(_db_snapshot(self.keys), before, "预填与表单只读，不写库")

    def test_chat_user_forms_copy_matches_dual_line_semantics(self):
        disable_text = " ".join(
            str(chat_write.WRITE_KINDS["user_disable"].get(key) or "")
            for key in ("title", "description", "summary")
        )
        for keyword in ("服务账号", "其他用户", "不需要重载"):
            self.assertIn(keyword, disable_text, "停用说明应写清：" + keyword)
        self.assertTrue(
            "立即" in disable_text or "认证失败" in disable_text,
            "停用说明应写清立即认证失败：" + disable_text,
        )

        enable_text = " ".join(
            str(chat_write.WRITE_KINDS["user_enable"].get(key) or "")
            for key in ("title", "description", "summary")
        )
        for keyword in ("登录账号", "不需要重载"):
            self.assertIn(keyword, enable_text, "启用说明应写清：" + keyword)
        self.assertTrue(
            "不会自动恢复" in enable_text or "不自动恢复" in enable_text or "不恢复" in enable_text,
            "启用说明应写清不恢复密钥：" + enable_text,
        )
        self.assertTrue(
            "单独启用" in enable_text or "重发" in enable_text or "重新签发" in enable_text,
            "启用说明应提示需单独启用或重发：" + enable_text,
        )

    def test_user_prefills_fail_closed_when_identity_model_incomplete(self):
        variants: list[tuple[str, str | None]] = [(table, None) for table in IDENTITY_TABLES]
        variants.extend([("virtual_keys", column) for column in KEY_OWNERSHIP_COLUMNS])
        for index, (missing_table, missing_column) in enumerate(variants):
            missing = missing_column or missing_table
            db_path = self.root / f"partial-{index}.db"
            create_identity_db(
                db_path,
                missing_table=missing_table if not missing_column else None,
                missing_key_column=missing_column,
            )
            with mock.patch.object(main, "KEYS_DB", str(db_path)):
                before = _db_snapshot(db_path)
                for kind, args in (
                    ("user_upsert", {"id": "u1"}),
                    ("user_disable", {"id": "u1"}),
                    ("user_enable", {"id": "u2"}),
                ):
                    with self.subTest(missing=missing, kind=kind):
                        proposed = chat_write.propose(kind, args)
                        self.assertFalse(proposed["ok"], proposed)
                        self.assertNotIn("form", proposed, "缺身份模型时不得出空表单")
                        error = str(proposed.get("error") or "")
                        _assert_migration_hint(self, error, missing)
                self.assertEqual(_db_snapshot(db_path), before, "预填失败不得写库")

        # 老库完全没有 users 表时也要给迁移提示，而不是泛化读错误
        old_db = self.root / "old-subjects.db"
        conn = sqlite3.connect(old_db)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
            CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);
            INSERT INTO organizations VALUES ('o1','t1','internal',1);
            """
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(old_db)):
            for kind, args in (
                ("user_upsert", {"id": "u1"}),
                ("user_disable", {"id": "u1"}),
                ("user_enable", {"id": "u1"}),
            ):
                with self.subTest(old_db=kind):
                    proposed = chat_write.propose(kind, args)
                    self.assertFalse(proposed["ok"], proposed)
                    _assert_migration_hint(self, str(proposed.get("error") or ""), "users")


class UserLifecycleRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.admin = self.root / "admin.db"
        self.registry = self.root / "reg.db"
        self.keys = self.root / "keys.db"
        self.usage = self.root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = account["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        create_identity_db(self.keys)
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
        )
        conn.commit()
        conn.close()
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-137",
            "must_change_password": False,
        }
        self.run_admin_calls: list[tuple[dict, bool]] = []

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append((doc, plan_only))
            changes = [
                {"op": op.get("op"), "id": op.get("id"), "before": None, "after": dict(op)}
                for op in doc.get("ops", [])
                if isinstance(op, dict)
            ]
            return 0, {"ok": True, "changes": changes, "reload_required": False}, None, None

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
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_plans", {}),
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

    async def test_form_validate_and_change_plan_reject_contradictory_user_upsert(self):
        before_keys = _db_snapshot(self.keys)
        before_registry = _db_snapshot(self.registry)

        bad_values = {
            "id": "u1",
            "kind": "internal",
            "login_name": "alice",
            "display_name": "Alice",
            "status": "disabled",
            "enabled": "true",
        }
        validated = await self.client.post(
            "/api/forms/validate", json={"kind": "user_upsert", "values": bad_values}
        )
        self.assertEqual(validated.status_code, 422, validated.text)
        body = validated.json()
        self.assertEqual(body.get("error"), "form_validation_failed")
        items = body.get("errors") or []
        self.assertTrue(
            any(
                item.get("field") in ("enabled", "status")
                and "启用" in str(item.get("message"))
                and "状态" in str(item.get("message"))
                for item in items
            ),
            body,
        )

        good_values = {**bad_values, "status": "active", "enabled": "true"}
        ok = await self.client.post("/api/forms/validate", json={"kind": "user_upsert", "values": good_values})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(ok.json().get("ok"))

        # 直接提交矛盾 op（不声明 form）：字段还原校验同样拒绝，不调用网关、零变化
        for op in (
            {"op": "user.upsert", "id": "u1", "kind": "internal", "status": "disabled", "enabled": True},
            {"op": "user.upsert", "id": "u1", "kind": "internal", "status": "active", "enabled": False},
            {"op": "user.upsert", "id": "u1", "kind": "internal", "status": "invited", "enabled": True},
        ):
            with self.subTest(op=op):
                response = await self.client.post(
                    "/api/change/plan", json={"ops": [op], "reason": "矛盾组合"}
                )
                self.assertEqual(response.status_code, 422, response.text)
                payload = response.json()
                self.assertEqual(payload.get("error"), "form_validation_failed")
                self.assertTrue(
                    any("启用" in str(item.get("message")) and "状态" in str(item.get("message")) for item in payload.get("errors", [])),
                    payload,
                )
        # 声明 form 的矛盾值同样在计划前拒绝
        declared = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{"op": "user.upsert", "id": "u1"}],
                "reason": "矛盾组合",
                "form": {"kind": "user_upsert", "values": bad_values},
            },
        )
        self.assertEqual(declared.status_code, 422, declared.text)
        self.assertEqual(declared.json().get("error"), "form_validation_failed")
        self.assertEqual(self.run_admin_calls, [], "矛盾组合不得调用网关")
        self.assertEqual(_db_snapshot(self.keys), before_keys)
        self.assertEqual(_db_snapshot(self.registry), before_registry)

    async def test_management_user_writes_reject_incomplete_identity_model(self):
        variants: list[tuple[str, str | None]] = [(table, None) for table in IDENTITY_TABLES]
        variants.extend([("virtual_keys", column) for column in KEY_OWNERSHIP_COLUMNS])
        ops = (
            {"op": "user.upsert", "id": "u-new", "kind": "internal", "enabled": True, "status": "active"},
            {"op": "user.disable", "id": "u1"},
            {"op": "user.enable", "id": "u2"},
        )
        for index, (missing_table, missing_column) in enumerate(variants):
            missing = missing_column or missing_table
            db_path = self.root / f"mgmt-partial-{index}.db"
            create_identity_db(
                db_path,
                missing_table=missing_table if not missing_column else None,
                missing_key_column=missing_column,
            )
            with mock.patch.object(main, "KEYS_DB", str(db_path)):
                before = _db_snapshot(db_path)
                for op in ops:
                    with self.subTest(missing=missing, op=op["op"]):
                        self.run_admin_calls.clear()
                        response = await self.client.post(
                            "/api/change/plan", json={"ops": [op], "reason": "老库写用户"}
                        )
                        body = response.text
                        rejected = response.status_code in (422, 503)
                        if response.status_code == 200:
                            try:
                                payload = response.json()
                            except ValueError:
                                payload = {}
                            rejected = payload.get("report", {}).get("ok") is False
                            self.assertIsNone(payload.get("change_token"), payload)
                        self.assertTrue(rejected, f"{missing}/{op['op']}: {response.status_code} {body}")
                        _assert_migration_hint(self, body, missing)
                        self.assertEqual(self.run_admin_calls, [], "老库在管理面写前即拒绝，不落库")
                        self.assertEqual(_db_snapshot(db_path), before, "老库拒绝后数据不变")

    async def test_no_user_write_permission_rejected_across_entry_points(self):
        self.assertTrue(perm.evaluate("platform_admin", "user.write").allowed)
        for role in ("ops", "cost_admin", "internal_readonly", "internal_member", "org_admin"):
            with self.subTest(role=role):
                self.assertFalse(perm.evaluate(role, "user.write").allowed)
                with mock.patch.object(main, "_role_of", return_value=role):
                    before_keys = _db_snapshot(self.keys)
                    before_registry = _db_snapshot(self.registry)
                    for method, path, payload in (
                        ("POST", "/api/forms/validate", {"kind": "user_upsert", "values": {"id": "u1", "kind": "internal", "status": "active", "enabled": "true"}}),
                        ("POST", "/api/change/plan", {"ops": [{"op": "user.upsert", "id": "u-new"}], "reason": "越权"}),
                        ("POST", "/api/change/plan", {"ops": [{"op": "user.disable", "id": "u1"}], "reason": "越权"}),
                        ("POST", "/api/change/plan", {"ops": [{"op": "user.enable", "id": "u2"}], "reason": "越权"}),
                    ):
                        response = await self.client.request(method, path, json=payload)
                        self.assertEqual(response.status_code, 403, response.text)
                        self.assertEqual(response.json().get("error"), "forbidden")
                        self.assertEqual(response.json().get("action"), "user.write")
                    # 直接拿一个计划令牌调应用接口：权限复核同样拒绝
                    main._plans["tok-137"] = {
                        "doc": {
                            "change_id": "c_perm_137",
                            "actor": "root",
                            "reason": "越权应用",
                            "ops": [{"op": "user.disable", "id": "u1"}],
                        },
                        "expires_at": time.time() + 600,
                        "used": False,
                        "confirm": {"confirmable": True},
                    }
                    applied = await self.client.post("/api/change/apply", json={"change_token": "tok-137"})
                    self.assertEqual(applied.status_code, 403, applied.text)
                    self.assertEqual(applied.json().get("error"), "forbidden")
                    main._plans.clear()
                    # 对话工具直接调用被拒
                    for tool in ("propose_user_upsert", "propose_user_disable", "propose_user_enable"):
                        result = chat_routes.run_tool(tool, {"id": "u1"}, role=role)
                        self.assertFalse(result.get("ok"), result)
                        self.assertIn("当前账号没有该工具权限", result.get("error", ""))
                    self.assertEqual(self.run_admin_calls, [])
                    self.assertEqual(_db_snapshot(self.keys), before_keys)
                    self.assertEqual(_db_snapshot(self.registry), before_registry)

        # 平台超管两线可用：对话工具可出表单，直连检查为允许
        for tool in ("propose_user_upsert", "propose_user_disable", "propose_user_enable"):
            result = chat_routes.run_tool(tool, {"id": "u1"}, role="platform_admin")
            self.assertTrue(result.get("ok"), (tool, result))
        self.assertTrue(chat_routes._tool_allowed("platform_admin", "propose_user_upsert"))
        self.assertFalse(chat_routes._tool_allowed("ops", "propose_user_upsert"))

    async def test_plan_only_and_cancel_leave_no_change(self):
        before_keys = _db_snapshot(self.keys)
        before_registry = _db_snapshot(self.registry)
        cases = (
            {"op": "user.upsert", "id": "u-new", "kind": "internal", "login_name": "new", "display_name": "新用户", "enabled": True, "status": "active"},
            {"op": "user.disable", "id": "u1"},
            {"op": "user.enable", "id": "u2"},
        )
        for op in cases:
            with self.subTest(op=op["op"]):
                self.run_admin_calls.clear()
                main._plans.clear()
                response = await self.client.post(
                    "/api/change/plan", json={"ops": [op], "reason": "预览取消"}
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body["report"]["ok"], body)
                self.assertEqual([call[1] for call in self.run_admin_calls], [True], "只预览不应用")
                self.assertEqual(_db_snapshot(self.keys), before_keys, "预览零变化")
                self.assertEqual(_db_snapshot(self.registry), before_registry)
                token = body.get("change_token")
                if token:
                    self.assertIn(token, main._plans)
                    # 取消预览 = 不调用应用接口；令牌仍未被使用，数据不变
                    self.assertFalse(main._plans[token]["used"])
        # 空令牌应用被拒且不触发网关
        self.run_admin_calls.clear()
        rejected = await self.client.post("/api/change/apply", json={"change_token": "cancelled-137"})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(rejected.json().get("error"), "change_token_invalid")
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(_db_snapshot(self.keys), before_keys)
        self.assertEqual(_db_snapshot(self.registry), before_registry)

    async def test_missing_user_disable_enable_prefills_rejected_without_change(self):
        before = _db_snapshot(self.keys)
        for kind in ("user_disable", "user_enable"):
            with self.subTest(kind=kind):
                proposed = chat_write.propose(kind, {"id": "u-missing"})
                self.assertFalse(proposed["ok"], proposed)
                self.assertIn("没有这个用户", proposed.get("error", ""))
                self.assertNotIn("form", proposed)
        for prefiller in (identity_prefills.prefill_user_disable, identity_prefills.prefill_user_enable):
            values, error = prefiller({"id": "u-missing"})
            self.assertIsNone(values)
            self.assertIn("没有这个用户", error or "")
        self.assertEqual(_db_snapshot(self.keys), before)


class UserAccountSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.admin = self.root / "admin.db"
        self.keys = self.root / "keys.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        create_identity_db(
            self.keys,
            seed=True,
            extra_keys=[
                {
                    "id": "k-active-personal",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-active-personal",
                    "enabled": 1,
                    "user_id": "u-active",
                    "organization_id": "o1",
                    "is_service_account": 0,
                },
                {
                    "id": "k-active-team",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-active-team",
                    "enabled": 1,
                    "user_id": "u-active",
                    "organization_id": "o1",
                    "team_id": "tm1",
                    "is_service_account": 0,
                },
                {
                    "id": "k-active-sa",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-active-sa",
                    "enabled": 1,
                    "user_id": "u-active",
                    "team_id": "tm1",
                    "is_service_account": 1,
                },
                {
                    "id": "k-other-user",
                    "tenant_id": "t1",
                    "key_hash": KEY_HASH_SENTINEL + "-other-user",
                    "enabled": 1,
                    "user_id": "u2",
                    "organization_id": "o1",
                    "is_service_account": 0,
                },
            ],
        )
        self.request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
        self.ctx = {"account_id": "root-137"}
        self.patches = [
            mock.patch.object(main, "_get_auth_store", return_value=self.store),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _account(self, account_id: str, login: str, *, active: bool) -> dict:
        _, invite = self.store.create_account(
            login, "internal", login.title(), created_by="test", account_id=account_id
        )
        if active:
            self.store.accept_invite(invite["token"], PASSWORD)
        return self.store.get_account(account_id)

    def _key_enabled(self, key_id: str) -> bool:
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute("SELECT enabled FROM virtual_keys WHERE id=?", (key_id,)).fetchone()
            return bool(row and row[0])
        finally:
            conn.close()

    def _user_row(self, user_id: str):
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute(
                "SELECT enabled, status FROM users WHERE id=?", (user_id,)
            ).fetchone()
        finally:
            conn.close()

    async def test_disable_syncs_accounts_and_enable_restores_only_active_identity_change(self):
        # 启用中账号：有密码、有会话、最近还登录过
        active = self._account("u-active", "active-login", active=True)
        session = self.store.create_session("u-active", "127.0.0.1", "uat")
        self.assertIsNotNone(self.store.resolve_session(session["token"]))
        self.store.record_auth_event(
            "login_success",
            target_account_id="u-active",
            login_name=active["login_name"],
            method="password",
            result="success",
        )
        # 待激活账号（未接受邀请）
        self._account("u-invited", "invited-login", active=False)
        # 原本已停用账号（无状态事件）
        self._account("u-already", "already-login", active=True)
        self.store.set_account_status("u-already", False)
        # 经账号管理单独停用的账号
        self._account("u-individual", "individual-login", active=True)
        self.store.set_account_status(
            "u-individual",
            False,
            audit={
                "event": "account_disabled",
                "actor_id": "admin",
                "target_account_id": "u-individual",
                "login_name": "individual-login",
                "method": "account_status",
                "result": "success",
                "detail": {"status_before": "active", "status_after": "disabled"},
            },
        )
        # 已停用但没有任何状态事件（缺事件失败关闭）
        self._account("u-noevent", "noevent-login", active=True)
        conn = sqlite3.connect(self.admin)
        conn.execute("UPDATE admin_accounts SET status='disabled' WHERE id='u-noevent'")
        conn.execute("DELETE FROM admin_auth_events WHERE target_account_id='u-noevent'")
        conn.commit()
        conn.close()

        # 初始会话事件：active 账号的会话可用
        self.assertEqual(self.store.get_account("u-active")["status"], "active")
        self.assertEqual(_status_events(self.store, "u-active"), [])

        # 1) 停用用户 u-active：登录账号停用、会话撤销、写 account_disabled 认证事件、级联停用非服务账号密钥
        await _sync_auth_account_status(
            main, self.ctx, self.request, [{"op": "user.disable", "id": "u-active"}], {"ok": True}
        )
        self.assertEqual(self.store.get_account("u-active")["status"], "disabled")
        self.assertIsNone(self.store.resolve_session(session["token"]), "停用后旧会话下一请求需重新登录")
        events = _status_events(self.store, "u-active")
        self.assertEqual(len(events), 1, events)
        disabled_event = events[0]
        self.assertEqual(disabled_event["event"], "account_disabled")
        self.assertEqual(disabled_event["method"], "identity_change")
        self.assertEqual(disabled_event["result"], "success")
        self.assertEqual(disabled_event["detail"].get("status_before"), "active")
        self.assertEqual(disabled_event["detail"].get("status_after"), "disabled")
        # 身份库用户停用，非服务账号密钥停用，服务账号密钥与其他用户密钥保留
        self.assertEqual(self._user_row("u-active"), (0, "disabled"))
        self.assertFalse(self._key_enabled("k-active-personal"))
        self.assertFalse(self._key_enabled("k-active-team"))
        self.assertTrue(self._key_enabled("k-active-sa"), "服务账号密钥保留")
        self.assertTrue(self._key_enabled("k-other-user"), "其他用户密钥不受影响")

        # 2) 启用用户 u-active：登录账号恢复启用；此前被级联停用的密钥保持停用
        await _sync_auth_account_status(
            main, self.ctx, self.request, [{"op": "user.enable", "id": "u-active"}], {"ok": True}
        )
        self.assertEqual(self.store.get_account("u-active")["status"], "active")
        events = _status_events(self.store, "u-active")
        self.assertEqual(len(events), 2, events)
        enabled_event = events[0]
        self.assertEqual(enabled_event["event"], "account_enabled")
        self.assertEqual(enabled_event["method"], "identity_change")
        self.assertEqual(enabled_event["detail"].get("status_before"), "disabled")
        self.assertEqual(enabled_event["detail"].get("status_after"), "active")
        self.assertFalse(self._key_enabled("k-active-personal"), "启用用户不自动恢复被级联停用的密钥")
        self.assertFalse(self._key_enabled("k-active-team"))
        self.assertTrue(self._key_enabled("k-active-sa"))
        self.assertTrue(self._key_enabled("k-other-user"))

        # 3) 待激活账号：停用用户时同步停用并记 status_before=invited；启用用户不恢复
        await _sync_auth_account_status(
            main, self.ctx, self.request, [{"op": "user.disable", "id": "u-invited"}], {"ok": True}
        )
        self.assertEqual(self.store.get_account("u-invited")["status"], "disabled")
        events = _status_events(self.store, "u-invited")
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["event"], "account_disabled")
        self.assertEqual(events[0]["method"], "identity_change")
        self.assertEqual(events[0]["detail"].get("status_before"), "invited")
        await _sync_auth_account_status(
            main, self.ctx, self.request, [{"op": "user.enable", "id": "u-invited"}], {"ok": True}
        )
        self.assertEqual(self.store.get_account("u-invited")["status"], "disabled", "待激活账号不因启用用户恢复")
        self.assertEqual(len(_status_events(self.store, "u-invited")), 1, "不应追加 account_enabled 事件")

        # 4) 原本已停用 / 单独停用 / 缺事件：停用用户不改动、启用用户保持停用
        for account_id, label in (
            ("u-already", "原本已停用"),
            ("u-individual", "账号管理单独停用"),
            ("u-noevent", "缺事件"),
        ):
            with self.subTest(account_id=account_id):
                before_count = len(_status_events(self.store, account_id))
                await _sync_auth_account_status(
                    main, self.ctx, self.request, [{"op": "user.disable", "id": account_id}], {"ok": True}
                )
                self.assertEqual(self.store.get_account(account_id)["status"], "disabled")
                self.assertEqual(len(_status_events(self.store, account_id)), before_count, label)
                await _sync_auth_account_status(
                    main, self.ctx, self.request, [{"op": "user.enable", "id": account_id}], {"ok": True}
                )
                self.assertEqual(self.store.get_account(account_id)["status"], "disabled", label)
                events = _status_events(self.store, account_id)
                self.assertFalse(
                    any(item["event"] == "account_enabled" and item["method"] == "identity_change" for item in events),
                    f"{label} 不应被启用：{events}",
                )

        # 5) 审计脱敏：认证事件里没有口令、口令哈希或会话令牌明文
        dump = json.dumps(self.store.list_auth_events(limit=200), ensure_ascii=False)
        self.assertNotIn(PASSWORD, dump)
        self.assertNotIn(session["token"], dump)
        self.assertNotIn("$argon2id$", dump)
        public = json.dumps(self.store.get_account("u-active"), ensure_ascii=False)
        self.assertNotIn("password_hash", public)

    async def test_enable_fails_closed_when_auth_events_unreadable(self):
        self._account("u-unreadable", "unreadable-login", active=True)
        await _sync_auth_account_status(
            main, self.ctx, self.request, [{"op": "user.disable", "id": "u-unreadable"}], {"ok": True}
        )
        self.assertEqual(self.store.get_account("u-unreadable")["status"], "disabled")
        conn = sqlite3.connect(self.admin)
        conn.execute("ALTER TABLE admin_auth_events RENAME TO admin_auth_events_off")
        conn.commit()
        conn.close()
        await _sync_auth_account_status(
            main, self.ctx, self.request, [{"op": "user.enable", "id": "u-unreadable"}], {"ok": True}
        )
        self.assertEqual(
            self.store.get_account("u-unreadable")["status"], "disabled", "读不到事件时失败关闭，保持停用"
        )


if __name__ == "__main__":
    unittest.main()
