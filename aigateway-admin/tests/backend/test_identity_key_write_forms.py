"""议题 #239：身份模型与密钥生命周期写表单（整行预填、停用状态保留、权限与二次验证）。

设计：docs/design/239-identity-key-write-forms.md。本文件只放测试与测试夹具，不改实现。
覆盖：
- AC-1：身份对象写表单全生命周期；编辑已有停用对象时整行预填并保留停用状态，显式启用才启用；
- AC-2：密钥可用模型对话表单回读身份库现状与失败关闭（缺密钥/缺库/缺列/坏值），其余密钥表单回读现状、
  非法轮换被拒、权限校验、二次验证与取消零变化、快捷日志与工具结果零明文；
- AC-3：按内部角色核对身份/密钥写表单可见性与直接调用拒绝、既有身份与密钥读工具不回归。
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
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.prefills import v12_prefills as v12
from server.system import catalog_governance

PLAINTEXT_SENTINEL = "agw-tenant-239-" + "a" * 64
KEY_WRITE_TOOLS = (
    "propose_key_create",
    "propose_key_revoke",
    "propose_key_rotate",
    "propose_key_set_allowed_models",
    "propose_key_set_note",
    "propose_key_set_alias",
    "propose_key_set_expiry",
    "propose_key_block",
    "propose_key_unblock",
    "propose_key_delete",
)
IDENTITY_WRITE_TOOLS = (
    "propose_user_upsert",
    "propose_user_disable",
    "propose_user_enable",
    "propose_user_delete",
    "propose_org_delete",
    "propose_org_member_upsert",
    "propose_org_member_remove",
    "propose_team_upsert",
    "propose_team_disable",
    "propose_team_enable",
    "propose_team_delete",
    "propose_team_member_upsert",
    "propose_team_member_remove",
    "propose_project_upsert",
    "propose_project_disable",
    "propose_project_delete",
    "propose_agent_upsert",
    "propose_agent_disable",
    "propose_agent_enable",
)


def _identity_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
            name TEXT, cost_center TEXT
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
            team_alias TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
            PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT,
            expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
            blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
        );
        """
    )
    rows = [
        "INSERT INTO organizations VALUES ('o-on','t1','internal',1,'研发部','CC-01')",
        "INSERT INTO organizations VALUES ('o-off','t1','internal',0,'停用组织','CC-02')",
        "INSERT INTO users VALUES ('u-on','t1','internal','alice','Alice','Alice',1,'active')",
        "INSERT INTO users VALUES ('u-off','t1','internal','bob','Bob','Bob',0,'disabled')",
        "INSERT INTO organization_memberships VALUES ('u-on','o-on','org_admin',1)",
        "INSERT INTO organization_memberships VALUES ('u-off','o-on','org_member',0)",
        "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center) VALUES ('o-empty','t1','internal',1,'空组织','')",
        "INSERT INTO organization_memberships VALUES ('u-on','o-empty','org_member',1)",
        """INSERT INTO teams VALUES ('tm-on','t1','o-on','团队一','team-one','研发团队',
            '["m-alpha", "m-beta"]',1)""",
        "INSERT INTO teams VALUES ('tm-off','t1','o-on','停用团队','team-off','停用',NULL,0)",
        "INSERT INTO team_memberships VALUES ('tm-on','u-on','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm-on','u-off','user',0)",
        "INSERT INTO projects VALUES ('p-on','t1','tm-on','proj-one','项目一','研发项目','[\"m-alpha\"]',1)",
        "INSERT INTO projects VALUES ('p-off','t1','tm-on','proj-off','停用项目',NULL,NULL,0)",
        "INSERT INTO agents VALUES ('a-on','t1','Agent 1',1,0)",
        "INSERT INTO agents VALUES ('a-off','t1','停用 Agent',0,0)",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id,
            default_application_id, default_tool_id, expires_at, key_prefix, created_at, note,
            allowed_models, blocked, key_alias, user_id, organization_id, team_id, project_id,
            agent_id, is_service_account)
            VALUES ('k-active','t1','hash-active',1,'p-on','app1','tool1','2099-01-01T00:00:00Z',
            'agw-act','2026-12-01T00:00:00Z','旧备注','["m-alpha", "m-beta"]',0,'旧别名','u-on','o-on','tm-on','p-on',NULL,0)""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-null','t1','hash-null',1,'2099-01-01T00:00:00Z','agw-null',
            '2026-12-01T00:00:00Z','',NULL,0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-empty','t1','hash-empty',1,'2099-01-01T00:00:00Z','agw-emp',
            '2026-12-01T00:00:00Z','','',0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-empty-list','t1','hash-list',1,'2099-01-01T00:00:00Z','agw-lst',
            '2026-12-01T00:00:00Z','','[]',0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-bad-json','t1','hash-bad',1,'2099-01-01T00:00:00Z','agw-bad',
            '2026-12-01T00:00:00Z','','{bad',0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-object','t1','hash-obj',1,'2099-01-01T00:00:00Z','agw-obj',
            '2026-12-01T00:00:00Z','','{"models": ["m-alpha"]}',0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-nonstring','t1','hash-mix',1,'2099-01-01T00:00:00Z','agw-mix',
            '2026-12-01T00:00:00Z','','["m-alpha", 1]',0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-plain','t1','hash-pln',1,'2099-01-01T00:00:00Z','agw-pln',
            '2026-12-01T00:00:00Z','','m-alpha',0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-disabled','t1','hash-off',0,'2099-01-01T00:00:00Z','agw-off',
            '2026-12-01T00:00:00Z','',NULL,0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-expired','t1','hash-exp',1,'2020-01-01T00:00:00Z','agw-exp',
            '2026-12-01T00:00:00Z','',NULL,0,'','u-on','o-on')""",
        """INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix,
            created_at, note, allowed_models, blocked, key_alias, user_id, organization_id)
            VALUES ('k-blocked','t1','hash-blk',1,'2099-01-01T00:00:00Z','agw-blk',
            '2026-12-01T00:00:00Z','',NULL,1,'','u-on','o-on')""",
    ]
    for sql in rows:
        conn.execute(sql)
    conn.commit()
    conn.close()


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
            upstream_model TEXT, base_url TEXT, enabled INTEGER
        );
        INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);
        INSERT INTO endpoints VALUES ('e-alpha','deepseek','m-alpha','openai_chat','m-alpha','https://example.invalid',1);
        INSERT INTO endpoints VALUES ('e-beta','deepseek','m-beta','openai_chat','m-beta','https://example.invalid',1);
        INSERT INTO endpoints VALUES ('e-gamma','deepseek','m-gamma','openai_chat','m-gamma','https://example.invalid',1);
        """
    )
    conn.commit()
    conn.close()


def _usage_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
        "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
    )
    conn.commit()
    conn.close()


class IdentityKeyWriteFormsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(str(self.admin)).initialize()
        _identity_db(self.keys)
        _registry_db(self.registry)
        _usage_db(self.usage)
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _enabled_field(self, proposed: dict) -> dict:
        return next(field for field in proposed["form"]["fields"] if field["name"] == "enabled")

    # ── AC-2：密钥可用模型对话表单回读现状（实现缺口，预期失败） ─────────────

    def test_key_set_allowed_models_prefill_reads_current_models_and_form_value(self):
        values, err = v12.prefill_key_set_allowed_models({"id": "k-active"})
        self.assertIsNone(err)
        self.assertEqual(values, {"id": "k-active", "allowed_models": "m-alpha, m-beta"})

        proposed = chat_write.propose("key_set_allowed_models", {"id": "k-active"})
        self.assertTrue(proposed["ok"], proposed)
        field = next(item for item in proposed["form"]["fields"] if item["name"] == "allowed_models")
        self.assertEqual(field["value"], "m-alpha, m-beta")

        for key_id in ("k-null", "k-empty", "k-empty-list"):
            values, err = v12.prefill_key_set_allowed_models({"id": key_id})
            self.assertIsNone(err, key_id)
            self.assertEqual(values["allowed_models"], "", key_id)

        # 显式传入参数仍优先于库现状
        values, err = v12.prefill_key_set_allowed_models(
            {"id": "k-active", "allowed_models": ["m-gamma", "m-beta"]}
        )
        self.assertIsNone(err)
        self.assertEqual(values["allowed_models"], "m-gamma, m-beta")
        values, err = v12.prefill_key_set_allowed_models({"id": "k-active", "allowed_models": "m-gamma"})
        self.assertIsNone(err)
        self.assertEqual(values["allowed_models"], "m-gamma")

        # 对话工具与预填共用同一回读逻辑
        via_tool = chat_routes.run_tool(
            "propose_key_set_allowed_models", {"id": "k-active"}, role="platform_admin"
        )
        self.assertTrue(via_tool["ok"], via_tool)
        self.assertEqual(via_tool["prefill"]["allowed_models"], "m-alpha, m-beta")

    def test_key_set_allowed_models_prefill_fails_closed_on_missing_key_or_db(self):
        values, err = v12.prefill_key_set_allowed_models({})
        self.assertIsNone(values)
        self.assertEqual(err, "要给密钥编号")
        values, err = v12.prefill_key_set_allowed_models({"id": "   "})
        self.assertIsNone(values)
        self.assertEqual(err, "要给密钥编号")

        values, err = v12.prefill_key_set_allowed_models({"id": "k-nope"})
        self.assertIsNone(values)
        self.assertIn("没有这把密钥：k-nope", err or "")

        proposed = chat_write.propose("key_set_allowed_models", {"id": "k-nope"})
        self.assertFalse(proposed["ok"])
        self.assertIn("没有这把密钥", proposed["error"])

        for bad_path in ("", str(self.root / "missing-keys.db")):
            with mock.patch.object(main, "KEYS_DB", bad_path):
                values, err = v12.prefill_key_set_allowed_models({"id": "k-active"})
                self.assertIsNone(values)
                self.assertIn("身份库", err or "")

        broken = self.root / "broken.db"
        broken.write_text("not a sqlite database", encoding="utf-8")
        with mock.patch.object(main, "KEYS_DB", str(broken)):
            values, err = v12.prefill_key_set_allowed_models({"id": "k-active"})
            self.assertIsNone(values)
            self.assertIn("身份库读不了", err or "")

    def test_key_set_allowed_models_prefill_fails_closed_on_missing_column_or_bad_value(self):
        for key_id in ("k-bad-json", "k-object", "k-nonstring", "k-plain"):
            values, err = v12.prefill_key_set_allowed_models({"id": key_id})
            self.assertIsNone(values, key_id)
            self.assertIn("格式", err or "", key_id)

        legacy = self.root / "legacy.db"
        conn = sqlite3.connect(legacy)
        conn.executescript(
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, key_prefix TEXT, enabled INTEGER);"
            "INSERT INTO virtual_keys VALUES ('k1','agw-legacy',1);"
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            values, err = v12.prefill_key_set_allowed_models({"id": "k1"})
            self.assertIsNone(values)
            self.assertIn("admin migrate --keys", err or "")
            self.assertIn("补齐", err or "")
            # 显式参数透传语义保持兼容（既有预填测试在老库上传参）
            values, err = v12.prefill_key_set_allowed_models(
                {"id": "k1", "allowed_models": ["m-alpha", "m-beta"]}
            )
            self.assertIsNone(err)
            self.assertEqual(values["allowed_models"], "m-alpha, m-beta")

    def test_key_allowed_models_validation_and_plan_reject_unknown_model(self):
        self.assertEqual(
            chat_write.validate_values(
                "key_set_allowed_models", {"id": "k-active", "allowed_models": "m-alpha, m-beta"}
            ),
            [],
        )
        self.assertTrue(
            chat_write.validate_values(
                "key_set_allowed_models", {"id": "k-active", "allowed_models": "m-alpha m-beta"}
            )
        )
        self.assertTrue(
            chat_write.validate_values(
                "key_set_allowed_models",
                {"id": "k-active", "allowed_models": ", ".join(f"m{i}" for i in range(65))},
            )
        )
        common = {
            "registry_db": str(self.registry),
            "keys_db": str(self.keys),
            "admin_db": str(self.admin),
            "usage_db": str(self.usage),
        }
        self.assertIsNone(
            catalog_governance.validate_v12_ops(
                [{"op": "key.set_allowed_models", "id": "k-active", "allowed_models": ["m-alpha", "m-beta"]}],
                **common,
            )
        )
        self.assertIn(
            "可用模型不存在：m-missing",
            catalog_governance.validate_v12_ops(
                [{"op": "key.set_allowed_models", "id": "k-active", "allowed_models": ["m-missing"]}],
                **common,
            )
            or "",
        )
        self.assertIn(
            "登记库不可读",
            catalog_governance.validate_v12_ops(
                [{"op": "key.set_allowed_models", "id": "k-active", "allowed_models": ["m-alpha"]}],
                **{**common, "registry_db": str(self.root / "missing-reg.db")},
            )
            or "",
        )

    # ── AC-1：身份对象整行预填与停用状态保留（历史守卫，变异验证） ─────────────

    def test_disabled_identity_objects_prefill_keeps_enabled_false(self):
        cases = [
            ("user_upsert", {"id": "u-off"}),
            ("team_upsert", {"id": "tm-off"}),
            ("project_upsert", {"id": "p-off"}),
            ("agent_upsert", {"id": "a-off"}),
            ("org_upsert", {"id": "o-off"}),
            ("org_member_upsert", {"user_id": "u-off", "organization_id": "o-on"}),
            ("team_member_upsert", {"team_id": "tm-on", "user_id": "u-off"}),
        ]
        for kind, args in cases:
            proposed = chat_write.propose(kind, args)
            self.assertTrue(proposed["ok"], (kind, proposed))
            self.assertFalse(proposed["prefill"]["enabled"], kind)
            self.assertEqual(self._enabled_field(proposed)["value"], "false", kind)

        # 改停用对象的其他字段时表单仍带着 enabled=false，不会被默认值重新启用
        disabled = chat_write.propose("user_upsert", {"id": "u-off"})["prefill"]
        disabled["display_name"] = "Bob 改名"
        self.assertIs(disabled["enabled"], False)
        self.assertEqual(chat_write.validate_values("user_upsert", disabled), [])
        # #137：显式启用必须同时把状态改成 active；只翻 enabled 会与 status=disabled 矛盾，必须被拒
        disabled["enabled"] = True
        conflict = chat_write.validate_values("user_upsert", disabled)
        self.assertTrue(any("启用" in item and "状态" in item for item in conflict), conflict)
        disabled["status"] = "active"
        self.assertEqual(chat_write.validate_values("user_upsert", disabled), [])

        # 新建对象默认启用
        for kind, args in [
            ("user_upsert", {"id": "u-new"}),
            ("team_upsert", {"id": "tm-new"}),
            ("project_upsert", {"id": "p-new", "team_id": "tm-on"}),
            ("agent_upsert", {"id": "a-new"}),
            ("org_upsert", {"id": "o-new"}),
            ("org_member_upsert", {"user_id": "u-on", "organization_id": "o-new"}),
            ("team_member_upsert", {"team_id": "tm-on", "user_id": "u-new"}),
        ]:
            proposed = chat_write.propose(kind, args)
            self.assertTrue(proposed["ok"], (kind, proposed))
            self.assertTrue(proposed["prefill"]["enabled"], kind)
            self.assertEqual(self._enabled_field(proposed)["value"], "true", kind)

    def test_identity_write_forms_cover_lifecycle_and_reject_bad_targets(self):
        lifecycle = [
            ("user_upsert", {"id": "u-on"}, "user.upsert"),
            ("user_disable", {"id": "u-on"}, "user.disable"),
            ("user_enable", {"id": "u-off"}, "user.enable"),
            ("user_delete", {"id": "u-on"}, "user.delete"),
            ("org_delete", {"id": "o-on"}, "org.delete"),
            ("org_member_upsert", {"user_id": "u-on", "organization_id": "o-on"}, "org.member.upsert"),
            ("org_member_remove", {"user_id": "u-on", "organization_id": "o-on"}, "org.member.remove"),
            ("team_upsert", {"id": "tm-on"}, "team.upsert"),
            ("team_disable", {"id": "tm-on"}, "team.disable"),
            ("team_enable", {"id": "tm-off"}, "team.enable"),
            ("team_delete", {"id": "tm-on"}, "team.delete"),
            ("team_member_upsert", {"team_id": "tm-on", "user_id": "u-on"}, "team.member.upsert"),
            ("team_member_remove", {"team_id": "tm-on", "user_id": "u-on"}, "team.member.remove"),
            ("project_upsert", {"id": "p-on"}, "project.upsert"),
            ("project_disable", {"id": "p-on"}, "project.disable"),
            ("project_delete", {"id": "p-on"}, "project.delete"),
            ("agent_upsert", {"id": "a-on"}, "agent.upsert"),
            ("agent_disable", {"id": "a-on"}, "agent.disable"),
            ("agent_enable", {"id": "a-off"}, "agent.enable"),
        ]
        for kind, args, expected_op in lifecycle:
            proposed = chat_write.propose(kind, args)
            self.assertTrue(proposed["ok"], (kind, proposed))
            self.assertEqual(proposed["op"], expected_op, kind)
            self.assertTrue(proposed["form"]["fields"], kind)

        self.assertIn("没有这个用户", chat_write.propose("user_disable", {"id": "u-nope"})["error"])
        self.assertIn("没有这个组织", chat_write.propose("org_delete", {"id": "o-nope"})["error"])
        self.assertIn(
            "不在该组织",
            chat_write.propose("org_member_remove", {"user_id": "u-on", "organization_id": "o-off"})["error"],
        )
        self.assertIn(
            "不在该团队",
            chat_write.propose("team_member_remove", {"team_id": "tm-off", "user_id": "u-on"})["error"],
        )
        self.assertIn("所属团队", chat_write.propose("project_upsert", {"id": "p-new"})["error"])
        self.assertIn("没有这个 Agent", chat_write.propose("agent_disable", {"id": "a-nope"})["error"])

        errors = chat_write.validate_values("user_upsert", {"id": "u-on", "kind": "bogus", "status": "bogus"})
        self.assertTrue(any("类型" in item for item in errors), errors)
        self.assertTrue(any("状态" in item for item in errors), errors)
        self.assertIn(
            "必填", " ".join(chat_write.validate_values("org_member_upsert", {"user_id": "u-on"}))
        )
        bad_role = chat_write.validate_values(
            "team_member_upsert", {"team_id": "tm-on", "user_id": "u-on", "role": "owner"}
        )
        self.assertTrue(any("团队角色" in item for item in bad_role), bad_role)

    # ── AC-2：密钥生命周期表单与非法轮换（历史守卫，变异验证） ─────────────────

    def test_key_lifecycle_forms_prefill_current_state_and_reject_illegal_rotate(self):
        note = chat_write.propose("key_set_note", {"id": "k-active"})
        self.assertTrue(note["ok"], note)
        self.assertEqual((note["prefill"]["key_prefix"], note["prefill"]["note"]), ("agw-act", "旧备注"))
        alias = chat_write.propose("key_set_alias", {"id": "k-active"})
        self.assertTrue(alias["ok"], alias)
        self.assertEqual(alias["prefill"]["key_alias"], "旧别名")
        expiry = chat_write.propose("key_set_expiry", {"id": "k-active"})
        self.assertTrue(expiry["ok"], expiry)
        self.assertEqual(expiry["prefill"]["current_expires_at"], "2099-01-01T00:00:00Z")
        self.assertEqual(expiry["prefill"]["expires_at"], "2099-01-01T00:00:00Z")
        past = chat_write.propose("key_set_expiry", {"id": "k-expired"})
        self.assertTrue(past["ok"], past)
        self.assertEqual(past["prefill"]["current_expires_at"], "2020-01-01T00:00:00Z")
        self.assertEqual(past["prefill"]["expires_at"], "2020-01-01T00:00:00Z")
        blocked = chat_write.propose("key_block", {"id": "k-blocked"})
        self.assertTrue(blocked["ok"], blocked)
        self.assertIs(blocked["prefill"]["blocked"], True)
        unblock = chat_write.propose("key_unblock", {"id": "k-active"})
        self.assertTrue(unblock["ok"], unblock)
        self.assertIs(unblock["prefill"]["blocked"], False)
        deleted = chat_write.propose("key_delete", {"id": "k-active"})
        self.assertTrue(deleted["ok"], deleted)
        self.assertEqual(deleted["prefill"]["key_prefix"], "agw-act")

        rotate = chat_write.propose("key_rotate", {"id": "k-active"})
        self.assertTrue(rotate["ok"], rotate)
        self.assertEqual(rotate["prefill"]["grace_hours"], "72")
        self.assertIn("agw-act", rotate["prefill"]["target"])
        self.assertEqual(rotate["prefill"]["old_expires_at"], "2099-01-01T00:00:00Z")
        explicit = chat_write.propose(
            "key_rotate",
            {"id": "k-active", "grace_hours": 12.5, "project_id": "", "new_expires_at": "2099-02-01T00:00:00Z"},
        )
        self.assertTrue(explicit["ok"], explicit)
        self.assertEqual(explicit["prefill"]["grace_hours"], "12.5")
        self.assertEqual(explicit["prefill"]["project_id"], "")
        self.assertEqual(explicit["prefill"]["new_expires_at"], "2099-02-01T00:00:00Z")

        self.assertFalse(chat_write.propose("key_rotate", {"id": "k-disabled"})["ok"])
        self.assertIn(
            "已停用或吊销", chat_write.propose("key_rotate", {"id": "k-disabled"}).get("error", "")
        )
        self.assertFalse(chat_write.propose("key_rotate", {"id": "k-expired"})["ok"])
        self.assertIn(
            "已经过期", chat_write.propose("key_rotate", {"id": "k-expired"}).get("error", "")
        )
        self.assertFalse(chat_write.propose("key_rotate", {"id": "k-blocked"})["ok"])
        self.assertIn(
            "临时封禁", chat_write.propose("key_rotate", {"id": "k-blocked"}).get("error", "")
        )
        self.assertFalse(chat_write.propose("key_rotate", {"id": "k-nope"})["ok"])
        self.assertIn(
            "没有这把密钥", chat_write.propose("key_rotate", {"id": "k-nope"}).get("error", "")
        )
        self.assertFalse(chat_write.propose("key_rotate", {"id": "k-active", "grace_hours": "abc"})["ok"])
        self.assertIn(
            "要是数字",
            chat_write.propose("key_rotate", {"id": "k-active", "grace_hours": "abc"}).get("error", ""),
        )
        self.assertFalse(chat_write.propose("key_rotate", {"id": "k-active", "grace_hours": 0})["ok"])
        self.assertIn(
            "0 到 8760",
            chat_write.propose("key_rotate", {"id": "k-active", "grace_hours": 0}).get("error", ""),
        )
        self.assertFalse(chat_write.propose("key_rotate", {"id": "k-active", "note": "x" * 257})["ok"])
        self.assertIn(
            "最长 256",
            chat_write.propose("key_rotate", {"id": "k-active", "note": "x" * 257}).get("error", ""),
        )

    def test_key_plaintext_never_leaks_to_chat_logs_or_tool_results(self):
        chat_logs.record_turn(
            str(self.admin),
            conversation_id="conv_239",
            account_id="root",
            role="platform_admin",
            user_message="签发密钥 " + PLAINTEXT_SENTINEL,
            answer="已签发 " + PLAINTEXT_SENTINEL,
            tool_calls=[
                {
                    "name": "propose_key_create",
                    "args": {"user_id": "u-on"},
                    "ok": True,
                    "result": {"ok": True, "prefill": {"user_id": "u-on"}},
                },
                {
                    "name": "key_create_result",
                    "args": {},
                    "ok": True,
                    "result": {"secret": PLAINTEXT_SENTINEL, "key_prefix": "agw-act"},
                },
            ],
            diagnostics=["plaintext=" + PLAINTEXT_SENTINEL],
            model="deepseek-flash",
            status="ok",
        )
        turns = chat_logs.list_turns(str(self.admin), conversation_id="conv_239")
        self.assertTrue(turns)
        blob = json.dumps(turns, ensure_ascii=False)
        self.assertNotIn(PLAINTEXT_SENTINEL, blob)
        self.assertIn("[已脱敏]", blob)
        conn = sqlite3.connect(self.admin)
        try:
            raw_rows = conn.execute("SELECT * FROM chat_turn_logs").fetchall()
        finally:
            conn.close()
        self.assertNotIn(PLAINTEXT_SENTINEL, str(raw_rows))

        # 共享查询显式传调用者范围：该测试类不建账号库，直接给不受限内部角色上下文
        unrestricted_ctx = {"account_id": "acc-144-test", "role": "platform_admin"}
        with mock.patch.object(main, "_role_of", return_value="platform_admin"):
            listed = chat_tools.tool_list_keys({}, unrestricted_ctx)
        self.assertTrue(listed.get("ok"), listed)
        active = next(row for row in listed["keys"] if row["id"] == "k-active")
        self.assertEqual(active["key_prefix"], "agw-act")
        self.assertEqual(active["default_project_id"], "p-on")
        self.assertEqual(active["default_application_id"], "app1")
        self.assertEqual(active["default_tool_id"], "tool1")
        self.assertNotIn("key_hash", active)
        self.assertNotIn(PLAINTEXT_SENTINEL, json.dumps(listed, ensure_ascii=False))

        proposed = chat_routes.run_tool("propose_key_create", {"user_id": "u-on"}, role="platform_admin")
        self.assertTrue(proposed["ok"], proposed)
        self.assertNotIn(PLAINTEXT_SENTINEL, json.dumps(proposed, ensure_ascii=False))

    # ── AC-3：权限、直接调用拒绝与读工具回归（历史守卫，变异验证） ─────────────

    def test_write_permissions_visibility_and_direct_guard_match_action_matrix(self):
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_set_allowed_models"], "key.write")
        self.assertEqual(perm.action_for_op("key.set_allowed_models"), "key.write")

        write_tools = KEY_WRITE_TOOLS + IDENTITY_WRITE_TOOLS
        for role in perm.INTERNAL_ROLES:
            expected = role == "platform_admin"
            schemas = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            for name in write_tools:
                self.assertEqual(chat_routes._tool_allowed(role, name, {}), expected, (role, name))
                self.assertEqual(name in schemas, expected, (role, name))
                if not expected:
                    denied = chat_routes.run_tool(name, {}, role=role)
                    self.assertFalse(denied["ok"], (role, name))
                    self.assertIn("权限", denied["error"], (role, name))

        # 既有身份与密钥读工具不回归：内部角色可见可用，内部成员被拒
        for name in ("list_users", "list_teams", "list_projects", "list_agents", "list_keys"):
            for role in perm.INTERNAL_ROLES:
                self.assertTrue(chat_routes._tool_allowed(role, name, {}), (role, name))
                self.assertIn(
                    name, {item["function"]["name"] for item in chat_routes._tool_schemas(role)}, (role, name)
                )
            self.assertFalse(chat_routes._tool_allowed("internal_member", name, {}), name)
            denied = chat_routes.run_tool(name, {}, role="internal_member")
            self.assertFalse(denied["ok"], name)
            self.assertIn("权限", denied["error"], name)

        users = chat_tools.tool_list_users({})
        self.assertTrue(users.get("ok"), users)
        self.assertEqual({row["id"] for row in users["users"]}, {"u-on", "u-off"})

    def test_sensitive_identity_and_key_ops_require_reauth(self):
        for op in (
            "key.create",
            "key.revoke",
            "key.set_expiry",
            "key.block",
            "key.unblock",
            "key.delete",
            "org.delete",
            "user.delete",
            "team.delete",
            "project.delete",
        ):
            self.assertEqual(main._sensitive_ops([{"op": op, "id": "x"}]), [op], op)
        for op in ("key.set_allowed_models", "key.set_note", "key.set_alias"):
            self.assertEqual(main._sensitive_ops([{"op": op, "id": "x"}]), [], op)


class SensitiveApplyTests(unittest.IsolatedAsyncioTestCase):
    """敏感操作二次验证与取消零变化：真实 /api/change/plan、/api/change/apply 路由。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.keys = root / "keys.db"
        self.registry = root / "reg.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perms = PermissionStore(self.admin)
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], "StrongPassw0rd!239")
        self.root_id = account["id"]
        self.perms.set_role(self.root_id, "platform_admin", updated_by="test")
        _identity_db(self.keys)
        _registry_db(self.registry)
        _usage_db(self.usage)
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-239",
        }
        self.run_admin_calls: list[tuple[dict, bool]] = []
        plan_report = {
            "ok": True,
            "changes": [{"op": "key.revoke", "id": "k-disabled", "before": {"enabled": 0}, "after": {"enabled": 0}}],
            "reload_required": False,
        }
        apply_report = {
            "ok": True,
            "changes": [{"op": "key.revoke", "id": "k-disabled"}],
            "reload_required": False,
        }

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.run_admin_calls.append((doc, plan_only))
            if plan_only:
                return 0, plan_report, None, None
            return 0, apply_report, None, None

        async def fake_gateway_reload():
            return {"called": True, "ok": True, "detail": None}

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perms),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def test_sensitive_apply_requires_reauth_and_cancel_leaves_no_change(self):
        planned = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "key.revoke", "id": "k-disabled"}], "reason": "测试吊销"},
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"])
        self.assertTrue(body["change_token"])
        self.assertEqual(body["reauth"]["required"], True)
        self.assertEqual(body["reauth"]["ops"], ["key.revoke"])
        self.assertEqual([item[1] for item in self.run_admin_calls], [True])

        # 取消（不调用 apply）：只做过预览，没有落库调用
        self.assertEqual([item[1] for item in self.run_admin_calls], [True])

        token = body["change_token"]
        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertIn("再次验证", missing.json()["message"])
        self.assertEqual([item[1] for item in self.run_admin_calls], [True])

        invalid = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": "bad"}
        )
        self.assertEqual(invalid.status_code, 403)
        self.assertEqual(invalid.json()["error"], "reauth_invalid")
        self.assertEqual([item[1] for item in self.run_admin_calls], [True])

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
        self.assertEqual([item[1] for item in self.run_admin_calls], [True, False])
        reused = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
        )
        self.assertEqual(reused.status_code, 422)


if __name__ == "__main__":
    unittest.main()
