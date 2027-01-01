"""议题 #140 配置组织预算与组织模型上限：测试方案配套单测（先失败；只写测试不改实现）。

覆盖：
- 共享配额契约：ChatUI 配额表单金额改美元 `max_amount`、旧字段 `max_amount_micros` 显式拒绝、
  全部作用域枚举与组织/密钥免重载说明；预填读取现有策略与页面 draft 一致；A2UI 金额美元展示；
  `/governance` 页面美元化（前端测试覆盖）；plan/apply 对 org/key 两类配额不重载、不写重载审计。
- AC-1：对话组织写表单开放模型上限字段与隐藏 `models_supported`、预填/校验与老库缺列默认值、
  页面与对话共用表单校验；模型存在性预览拒绝、取消零变化；新建组织同时设置模型上限。
- AC-2：组织预算美元口径、留空/0/-1、层级冲突中文可读文案（点名下层对象与双方数值）、
  不存在/停用组织拒绝、缺/错二次验证 403 零变化、正确后落库且不重载；确认卡重载行。
- AC-4：无组织写权限/无配额写权限入口与直接提交 403 零变化；绑定组织管理员仅见绑定组织、跨组织读 404；
  审计文档无敏感字段。

夹具全部用临时 SQLite 与明显测试哨兵，不读 `.local/` 或 `keys/`；不硬编码易漂移的全局计数。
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
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.validation import validate_detailed
from server.chat.prefills import config_prefills as cp
from server.chat.prefills import v12_prefills as v12
from server.core.v12_schema import V12_SCHEMA_SQL
from server.system import catalog_governance as governance

PASSWORD = "StrongPassw0rd!-140"
WRONG_PASSWORD = "StrongPassw0rd!-140-wrong"

SCOPES_ZH = ("组织", "团队", "团队成员", "项目", "用户", "密钥", "Agent")

REGISTRY_DDL = """
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
CREATE TABLE endpoints (
    id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
    upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER
);
CREATE TABLE model_groups (
    id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER,
    default_context_window INTEGER, default_max_output_tokens INTEGER,
    sort_strategy TEXT, sort_order INTEGER
);
CREATE TABLE model_group_visibility (model_group_id TEXT, org_id TEXT);
CREATE TABLE quota_policies (
    scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month',
    max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER,
    concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft',
    overage_action TEXT NOT NULL DEFAULT 'alert', reason TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (scope_kind, scope_id)
);
INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);
INSERT INTO endpoints VALUES ('e-alpha', 'deepseek', 'm-alpha', 'openai_chat', 'm-alpha', 'https://api.example.test', 'chat', 10, 1);
INSERT INTO endpoints VALUES ('e-beta', 'deepseek', 'm-beta', 'anthropic_messages', 'm-beta', 'https://api.example.test', 'chat', 10, 1);
INSERT INTO model_groups VALUES ('m-alpha', 'Alpha', '', 1, NULL, NULL, 'priority', 1);
INSERT INTO model_groups VALUES ('m-beta', 'Beta', '', 1, NULL, NULL, 'priority', 2);
"""

KEYS_DDL = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
    name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT
);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT,
    display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE organization_memberships (
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
);
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT,
    description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE agents (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
    kill_switch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
CREATE TABLE virtual_keys (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, enabled INTEGER NOT NULL,
    allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,
    agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
);
INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
    VALUES ('org-a', 't1', 'internal', 1, '研发部', 'CC-1001', '张三（测试联系人）', 'owner-140@example.com', '["m-alpha"]');
INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
    VALUES ('org-b', 't1', 'external', 1, '合作方', 'CC-2002', NULL, NULL, NULL);
INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
    VALUES ('org-off', 't1', 'external', 0, '已停用组织', '', NULL, NULL, '["m-alpha"]');
INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
    VALUES ('u1', 't1', 'internal', 'alice', 'Alice', 1, 'active');
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
    VALUES ('u1', 'org-a', 'org_admin', 1);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-a', 't1', 'org-a', '团队 A', NULL, NULL, 1, NULL);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', 'u1', 'admin', 1);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-a', 't1', 'tm-a', NULL, '项目 A', NULL, 1, NULL);
INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('agent-a', 't1', 'Agent A', 1, 0);
INSERT INTO dictionary_entries VALUES ('application', 'app1', 't1', '应用一', 1);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
    VALUES ('k1', 't1', 'h-k1', 1, NULL, 'u1', 'org-a', 'tm-a', 'p-a', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account)
    VALUES ('k2', 't1', 'h-k2', 1, NULL, 'u1', 'org-off', NULL, NULL, NULL, 0);
"""

SEED_QUOTA_SQL = (
    "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, "
    "rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) VALUES "
    "('org', 'org-a', 'month', 5000000, 100000, 100, 10, 100, 5, 'soft', 'alert', '原始组织预算', 'root', '2026-12-01T00:00:00Z'),"
    "('org', 'org-b', 'month', 9000000, NULL, 200, NULL, NULL, NULL, 'hard', 'reject', '对照组织', 'root', '2026-12-01T00:00:00Z'),"
    "('team', 'tm-a', 'month', 1000000, 50000, 50, NULL, NULL, NULL, 'soft', 'alert', '团队上限', 'root', '2026-12-01T00:00:00Z')"
)


def _write_sqlite(path: Path, sql: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def _rows(path: Path, sql: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


class _Base140(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        _write_sqlite(self.admin, V12_SCHEMA_SQL)
        _write_sqlite(self.registry, REGISTRY_DDL + SEED_QUOTA_SQL)
        _write_sqlite(self.keys, KEYS_DDL)
        _write_sqlite(
            self.usage,
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, "
            "virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, "
            "failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, "
            "not_captured INTEGER, last_ts TEXT, user_id TEXT, team_id TEXT, agent_id TEXT);",
        )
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

    def _quota_row(self, scope_kind: str, scope_id: str) -> dict | None:
        rows = _rows(
            self.registry,
            "SELECT * FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope_kind, scope_id),
        )
        return rows[0] if rows else None

    def _org_row(self, org_id: str) -> dict | None:
        rows = _rows(self.keys, "SELECT * FROM organizations WHERE id = ?", (org_id,))
        return rows[0] if rows else None


class SharedQuotaContract140Tests(_Base140):
    """共享配额契约（#140 主文档）：表单规格、金额口径、旧字段拒绝、预填与 A2UI 展示。"""

    def test_shared_quota_form_spec_usd_fields_scopes_and_reload_note(self):
        upsert = chat_write.WRITE_KINDS["quota_upsert"]
        fields = {field["name"]: field for field in upsert["fields"]}
        self.assertIn("max_amount", fields, "对话配额表单金额字段应改为 max_amount")
        self.assertNotIn("max_amount_micros", fields, "对话表单不得再暴露 max_amount_micros")
        self.assertIn("max_amount", upsert["properties"], "工具声明 properties 同步为 max_amount")
        self.assertNotIn("max_amount_micros", upsert["properties"])
        self.assertIn("美元", fields["max_amount"]["label"], "金额字段标签要写清美元")
        for name in ("quota_upsert", "quota_remove"):
            meta = chat_write.WRITE_KINDS[name]
            combined = str(meta.get("description") or "") + " " + str(meta.get("summary") or "")
            for scope in SCOPES_ZH:
                self.assertIn(scope, combined, f"{name} 范围枚举要覆盖 {scope}")
            self.assertRegex(combined, r"不需要重载|免重载|立即生效", f"{name} 要写清组织/密钥免重载")
            self.assertIn("重载", combined, f"{name} 要写清其他作用域仍需重载")
            self.assertNotIn("组织 / 项目 / 密钥三级", combined, f"{name} 不得保留旧的三级范围说明")
            self.assertNotIn("三级", combined, f"{name} 不得再把范围写成三级")
        # 说明区分「组织/密钥实时」与「其他作用域需要重载」
        upsert_note = str(upsert["description"])
        self.assertRegex(upsert_note, r"组织.{0,20}密钥|密钥.{0,20}组织")
        self.assertRegex(upsert_note, r"不需(?:要)?重载|免重载|立即生效")

    def test_shared_quota_validation_usd_precision_counts_and_legacy_field_rejection(self):
        valid = [
            {"max_amount": ""},
            {"max_amount": None},
            {"max_amount": "-1"},
            {"max_amount": "0"},
            {"max_amount": "0.000001"},
            {"max_amount": "12.5"},
            {"max_amount": " 1234567.123456 "},
            {"max_amount": "9007199254.740991"},
            {"max_requests": ""},
            {"max_requests": "-1"},
            {"max_requests": "0"},
            {"max_requests": "9007199254740991"},
            {"max_tokens": "9007199254740991"},
            {"rpm": "60"},
            {"tpm": "1000"},
            {"concurrency": "5"},
        ]
        base = {"scope_kind": "org", "scope_id": "org-a", "period": "month"}
        for extra in valid:
            with self.subTest(valid=extra):
                self.assertEqual(
                    chat_write.validate_values("quota_upsert", {**base, **extra}), [], extra
                )

        invalid = [
            {"max_amount": "1.0000001"},
            {"max_amount": "-2"},
            {"max_amount": "-0.5"},
            {"max_amount": "abc"},
            {"max_amount": "1e3"},
            {"max_amount": "1,000"},
            {"max_amount": ".5"},
            {"max_amount": "12."},
            {"max_amount": "+1"},
            {"max_amount": "9007199254.740992"},
            {"max_requests": "1.5"},
            {"max_requests": "-2"},
            {"max_requests": "9007199254740992"},
            {"max_tokens": "abc"},
            {"reason": "r" * 257},
        ]
        for extra in invalid:
            with self.subTest(invalid=extra):
                errors = chat_write.validate_values("quota_upsert", {**base, **extra})
                self.assertTrue(errors, extra)
        # 金额错误字段级可读原因
        detailed = validate_detailed(
            "quota_upsert", {**base, "max_amount": "1.0000001"}, chat_write.WRITE_KINDS
        )
        self.assertTrue(any(item["field"] == "max_amount" and item["message"] for item in detailed))

        legacy_rejected = [
            {"max_amount_micros": "5000000"},
            {"max_amount_micros": 5000000},
            {"max_amount_micros": "0"},
            {"max_amount_micros": 0},
            {"max_amount_micros": "5000000", "max_amount": "5"},
            {"max_amount_micros": 0, "max_amount": "0"},
        ]
        for extra in legacy_rejected:
            with self.subTest(legacy=extra):
                errors = chat_write.validate_values("quota_upsert", {**base, **extra})
                self.assertTrue(errors, f"非空旧字段 max_amount_micros 必须显式拒绝：{extra}")
                joined = " ".join(errors)
                self.assertIn("max_amount", joined, "拒绝原因应提示改用 max_amount")
                self.assertIn("max_amount_micros", joined)
        for empty in ({"max_amount_micros": ""}, {"max_amount_micros": None}):
            with self.subTest(legacy_empty=empty):
                self.assertEqual(chat_write.validate_values("quota_upsert", {**base, **empty}), [], empty)

    def test_shared_quota_prefill_reads_existing_policy_and_explicit_args_override(self):
        values, err = v12.prefill_quota_upsert({"scope_kind": "org", "scope_id": "org-a"})
        self.assertIsNone(err)
        self.assertEqual(
            values,
            {
                "scope_kind": "org",
                "scope_id": "org-a",
                "period": "month",
                "max_amount": "5",
                "max_tokens": "100000",
                "max_requests": "100",
                "rpm": "10",
                "tpm": "100",
                "concurrency": "5",
                "limit_mode": "soft",
                "overage_action": "alert",
                "reason": "原始组织预算",
            },
            "预填应与页面 quotaPolicyToDraft 一一对应，金额按美元文本回填",
        )

        # 金额换算边界：0.000001 / -1 / 0 / null
        for micros, expected in ((1, "0.000001"), (-1, "-1"), (0, "0"), (None, "")):
            conn = sqlite3.connect(self.registry)
            conn.execute(
                "UPDATE quota_policies SET max_amount_micros = ? WHERE scope_kind='org' AND scope_id='org-b'",
                (micros,),
            )
            conn.commit()
            conn.close()
            got, err = v12.prefill_quota_upsert({"scope_kind": "org", "scope_id": "org-b"})
            self.assertIsNone(err)
            self.assertEqual(got["max_amount"], expected, micros)

        # 显式入参覆盖现状，其余字段仍取库
        overridden, err = v12.prefill_quota_upsert(
            {"scope_kind": "org", "scope_id": "org-a", "max_amount": "99.5", "period": "day", "reason": "新理由"}
        )
        self.assertIsNone(err)
        self.assertEqual(overridden["max_amount"], "99.5")
        self.assertEqual(overridden["period"], "day")
        self.assertEqual(overridden["reason"], "新理由")
        self.assertEqual(overridden["max_tokens"], "100000", "未显式入参的字段仍取现有策略")
        self.assertEqual(overridden["limit_mode"], "soft")

        # 无现有策略：沿用入参/默认值
        none_values, err = v12.prefill_quota_upsert({"scope_kind": "team", "scope_id": "tm-none"})
        self.assertIsNone(err)
        self.assertEqual(none_values["scope_kind"], "team")
        self.assertEqual(none_values["scope_id"], "tm-none")
        self.assertEqual(none_values["period"], "month")
        self.assertEqual(none_values["max_amount"], "")
        self.assertEqual(none_values["limit_mode"], "soft")
        self.assertEqual(none_values["overage_action"], "alert")

        # 对话 propose 使用同一预填：表单字段 max_amount 值为美元文本，无旧字段
        proposed = chat_write.propose("quota_upsert", {"scope_kind": "org", "scope_id": "org-a"})
        self.assertTrue(proposed.get("ok"), proposed)
        fields = {field["name"]: field for field in proposed["form"]["fields"]}
        self.assertEqual(fields["max_amount"]["value"], "5")
        self.assertNotIn("max_amount_micros", fields)

    def test_shared_quota_a2ui_table_displays_usd_amounts(self):
        policies = [
            {
                "scope_kind": "org", "scope_id": "o-null", "period": "month", "max_requests": None,
                "max_tokens": None, "max_amount_micros": None, "limit_mode": "soft",
                "overage_action": "alert", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "org", "scope_id": "o-pos", "period": "month", "max_requests": 10,
                "max_tokens": 20, "max_amount_micros": 5_000_000, "limit_mode": "hard",
                "overage_action": "reject", "used_percent": 42, "remaining": {}, "over_by": {},
                "usage": {"requests": 1, "tokens": 2, "spent_micros": 1, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "org", "scope_id": "o-zero", "period": "month", "max_requests": 0,
                "max_tokens": -1, "max_amount_micros": 0, "limit_mode": "soft",
                "overage_action": "alert", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "org", "scope_id": "o-unlimited", "period": "month", "max_requests": -1,
                "max_tokens": -1, "max_amount_micros": -1, "limit_mode": "soft",
                "overage_action": "alert", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "org", "scope_id": "o-frac", "period": "month", "max_requests": None,
                "max_tokens": None, "max_amount_micros": 1_234_567_891, "limit_mode": "soft",
                "overage_action": "alert", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
        ]
        with mock.patch("server.system.catalog_governance.read_quotas", return_value=policies):
            result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(result["ok"], result)
        policy = result["policies"][1]
        self.assertEqual(policy["max_amount_micros"], 5_000_000, "list_quotas 返回字段不变")
        blocks, diag = chat_a2ui.blocks_for_tool("list_quotas", result, "p140")
        self.assertEqual(diag, [])
        rows = {row[1]: row for row in blocks[0]["rows"]}
        self.assertEqual(rows["o-null"][5], "继承")
        self.assertEqual(rows["o-pos"][5], "$5", "正数金额按美元展示")
        self.assertEqual(rows["o-zero"][5], "禁止")
        self.assertEqual(rows["o-unlimited"][5], "不限")
        self.assertEqual(rows["o-frac"][5], "$1,234.567891", "千分位、最多 6 位小数")

    def test_ac1_chat_org_models_form_prefill_validation_and_old_db_flag(self):
        meta = chat_write.WRITE_KINDS["org_upsert"]
        self.assertIn("models", meta["properties"], "org_upsert properties 应增加 models")
        self.assertIn("models_supported", meta.get("hidden") or (), "org_upsert 隐藏默认值加入 models_supported")
        fields = {field["name"]: field for field in meta["fields"]}
        self.assertIn("models", fields, "对话组织表单应有可见的可用模型上限字段")
        self.assertIn("模型", fields["models"]["label"])
        help_text = str(fields["models"].get("help") or "") + str(meta.get("description") or "")
        self.assertIn("清空", help_text)
        self.assertRegex(help_text, r"迁移|缺列")
        description = str(meta.get("description") or "")
        for needle in ("模型上限", "启用状态"):
            self.assertIn(needle, description, "表单说明改为可维护展示名、成本中心、模型上限与启用状态")
        self.assertIn("联系人", description, "联系人仍保留原值")

        values, err = cp.prefill_org_upsert({"id": "org-a"})
        self.assertIsNone(err)
        self.assertEqual(values["models"], "m-alpha", "已有组织预填原模型名单（逗号分隔）")
        self.assertEqual(values["models_supported"], "1")
        created, err = cp.prefill_org_upsert({"id": "org-new"})
        self.assertIsNone(err)
        self.assertEqual(created.get("models"), "")
        self.assertEqual(created["models_supported"], "1", "新建也探测 models 列")

        proposed = chat_write.propose("org_upsert", {"id": "org-a"})
        self.assertTrue(proposed.get("ok"), proposed)
        form_fields = {field["name"]: field for field in proposed["form"]["fields"]}
        self.assertEqual(form_fields["models"]["value"], "m-alpha")
        self.assertEqual(proposed["defaults"].get("models_supported"), "1")
        self.assertEqual(proposed["defaults"].get("contact_name"), "张三（测试联系人）")

        # 校验：模型名逐项按 team/project 同规则；非法或超长拒绝，空与合法通过
        base = {"id": "org-a", "kind": "internal", "enabled": "true", "name": "研发部"}
        self.assertEqual(chat_write.validate_values("org_upsert", {**base, "models": ""}), [])
        self.assertEqual(
            chat_write.validate_values("org_upsert", {**base, "models": "m-alpha, m-beta"}), []
        )
        self.assertEqual(
            chat_write.validate_values("org_upsert", {**base, "models": "m-alpha，m-beta"}), []
        )
        for bad in ("bad model", "m" * 65, "m-alpha,,bad model"):
            with self.subTest(models=bad):
                errors = chat_write.validate_values("org_upsert", {**base, "models": bad})
                self.assertTrue(errors, bad)
                joined = " ".join(errors)
                self.assertIn("模型", joined)

        # 老库缺 models 列：models_supported=0，仍是可见字段（帮助提示先迁移），预填不误报支持
        old_keys = Path(self.tmp.name) / "keys-old.db"
        _write_sqlite(
            old_keys,
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, "
            "enabled INTEGER NOT NULL, name TEXT, cost_center TEXT);"
            "INSERT INTO organizations VALUES ('org-old', 't1', 'internal', 1, '老库组织', 'CC-1');",
        )
        with mock.patch.object(main, "KEYS_DB", str(old_keys)):
            old_values, err = cp.prefill_org_upsert({"id": "org-old"})
            self.assertIsNone(err)
            self.assertEqual(old_values["models_supported"], "0")
            self.assertEqual(old_values.get("models"), "")
            old_new, err = cp.prefill_org_upsert({"id": "org-old-new"})
            self.assertIsNone(err)
            self.assertEqual(old_new["models_supported"], "0")
            old_proposed = chat_write.propose("org_upsert", {"id": "org-old"})
            self.assertTrue(old_proposed.get("ok"), old_proposed)
            self.assertEqual(old_proposed["defaults"].get("models_supported"), "0")
            self.assertIn(
                "models", {field["name"] for field in old_proposed["form"]["fields"]},
                "旧库缺列页面隐藏字段，对话表单仍可见并提示先迁移，由隐藏默认值不误发空名单",
            )

    def test_ac1_org_models_validation_v12_preview_and_registry_unreadable_message(self):
        kw = dict(
            registry_db=str(self.registry),
            keys_db=str(self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )
        valid = {
            "op": "org.upsert", "id": "org-new", "kind": "internal", "enabled": True,
            "name": "新组织", "models": ["m-alpha", "m-beta"],
        }
        self.assertIsNone(governance.validate_v12_ops([valid], **kw))
        # 编辑已有组织清空（空名单）也通过引用校验
        self.assertIsNone(
            governance.validate_v12_ops(
                [{"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "models": []}], **kw
            )
        )
        missing = governance.validate_v12_ops(
            [{**valid, "models": ["m-alpha", "m-missing"]}], **kw
        )
        self.assertIn("可用模型不存在", missing or "")
        self.assertIn("m-missing", missing or "")
        # 登记库不可读文案补「组织」
        unreadable = governance.validate_v12_ops([valid], **{**kw, "registry_db": None})
        self.assertIn("组织", unreadable or "")
        self.assertIn("团队", unreadable or "")
        self.assertIn("项目", unreadable or "")

    def test_ac2_org_quota_hierarchy_conflict_message_is_chinese_and_actionable(self):
        kw = dict(
            registry_db=str(self.registry),
            keys_db=str(self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )
        # 降低组织请求上限到 40，与下層团队 tm-a（50）冲突
        message = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 40}],
            **kw,
        )
        self.assertTrue(message, "低于下层上限应拒绝")
        self.assertIn("请求上限", message, "字段名应为中文字段标签")
        self.assertNotIn("max_requests", message, "冲突文案不得保留英文字段名")
        self.assertIn("tm-a", message, "冲突文案要点名下层对象")
        self.assertIn("50", message)
        self.assertIn("40", message)
        self.assertIn("org-a", message)

        # 金额字段同样用中文标签，点名下层对象与双方数值
        amount_message = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_amount_micros": 500000}],
            **kw,
        )
        self.assertTrue(amount_message)
        self.assertIn("金额上限", amount_message)
        self.assertNotIn("max_amount_micros", amount_message)
        self.assertIn("tm-a", amount_message)
        self.assertIn("1000000", amount_message)
        self.assertIn("500000", amount_message)

        # 不低于下层：通过；团队改低而项目策略超过新团队上限：中文字段 + 项目对象
        self.assertIsNone(
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "max_requests": 100}], **kw
            )
        )
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests) VALUES ('project', 'p-a', 'month', 60)"
        )
        conn.commit()
        conn.close()
        team_msg = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "max_requests": 45}], **kw
        )
        self.assertTrue(team_msg)
        self.assertIn("请求上限", team_msg)
        self.assertIn("p-a", team_msg)
        self.assertNotIn("max_requests", team_msg)

    def test_ac4_org_quota_object_validation_rejects_missing_and_disabled_org(self):
        kw = dict(
            registry_db=str(self.registry),
            keys_db=str(self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )
        missing = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-missing", "max_requests": 10}], **kw
        )
        self.assertTrue(missing)
        self.assertIn("不存在", missing)
        self.assertIn("org-missing", missing)
        disabled = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-off", "max_requests": 10}], **kw
        )
        self.assertTrue(disabled)
        self.assertIn("已停用", disabled)
        self.assertIn("org-off", disabled)
        disabled_remove = governance.validate_v12_ops(
            [{"op": "quota.remove", "scope_kind": "org", "scope_id": "org-off"}], **kw
        )
        self.assertTrue(disabled_remove)
        self.assertIn("已停用", disabled_remove)


class OrgBudgetRoutes140Tests(unittest.IsolatedAsyncioTestCase):
    """管理面路由：计划/应用/二次验证/权限与绑定范围/确认卡重载行。"""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        _write_sqlite(self.admin, V12_SCHEMA_SQL)
        self.perm = PermissionStore(self.admin)
        _write_sqlite(self.registry, REGISTRY_DDL + SEED_QUOTA_SQL)
        _write_sqlite(self.keys, KEYS_DDL)
        _write_sqlite(
            self.usage,
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, "
            "virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, "
            "failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, "
            "not_captured INTEGER, last_ts TEXT, user_id TEXT, team_id TEXT, agent_id TEXT);",
        )

        self.accounts: dict[str, str] = {}
        self.roles: dict[str, str] = {}
        for login, role in (
            ("root", "platform_admin"),
            ("cost", "cost_admin"),
            ("ops", "ops"),
            ("readonly", "internal_readonly"),
        ):
            account = self._create_account(login)
            self.accounts[login] = account
            self.roles[account] = role
            self.perm.set_role(account, role, updated_by="test")
        # 绑定组织管理员（org_admin）与组织成员（org_member）：角色由成员关系体现，roles 字典手动映射
        orgadmin = self._create_account("orgadmin")
        orgmember = self._create_account("orgmember")
        self.accounts["orgadmin"] = orgadmin
        self.accounts["orgmember"] = orgmember
        self.roles[orgadmin] = "org_admin"
        self.roles[orgmember] = "org_member"
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?, 'org-a', 'org_admin', 1)",
            (orgadmin,),
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?, 'org-a', 'org_member', 1)",
            (orgmember,),
        )
        conn.commit()
        conn.close()

        self.current_login = "root"
        self.ctx = self._ctx_for("root")
        self.admin_calls: list[dict] = []
        self.plan_override: tuple | None = None
        self.apply_override: tuple | None = None
        self.impact = {"available": True, "model_groups": [], "organizations": []}

        async def fake_run_admin(doc, plan_only):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
            if self.plan_override is not None and plan_only:
                return self.plan_override
            if self.apply_override is not None and not plan_only:
                return self.apply_override
            changes = [
                {"op": str(op.get("op")), "id": str(op.get("id") or (str(op.get("scope_kind")) + "/" + str(op.get("scope_id")) if op.get("scope_kind") else ""))}
                for op in doc.get("ops") or []
                if isinstance(op, dict)
            ]
            if not plan_only:
                self._apply_doc(doc)
            report = {
                "ok": True,
                "changes": changes,
                "reload_required": self._reload_required(doc),
                "errors": [],
            }
            return (0, report, None, None)

        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.roles.get(account_id or self.accounts[self.current_login])),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_estimate_impact", side_effect=lambda report: self.impact),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_gateway_sees_expiry", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", __import__("server.auth.store", fromlist=["LoginRateLimiter"]).LoginRateLimiter(60, 10, 300)),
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

    def _create_account(self, login_name: str) -> str:
        account, invite = self.store.create_account(login_name, "internal", login_name.title(), created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        return account["id"]

    def _ctx_for(self, login: str) -> dict:
        account = self.accounts[login]
        return {
            "account_id": account,
            "login_name": login,
            "display_name": login,
            "kind": "internal",
            "session_id": "sess-140-" + login,
        }

    def _as(self, login: str) -> None:
        self.current_login = login
        self.ctx = self._ctx_for(login)

    def _apply_doc(self, doc: dict) -> None:
        """按网关同语义把成功应用的操作写到临时库，供零变化/落库对照。"""
        conn = sqlite3.connect(self.keys)
        reg = sqlite3.connect(self.registry)
        try:
            for op in doc.get("ops") or []:
                if not isinstance(op, dict):
                    continue
                name = str(op.get("op") or "")
                if name == "org.upsert":
                    row = conn.execute("SELECT models FROM organizations WHERE id = ?", (op.get("id"),)).fetchone()
                    models = op.get("models")
                    stored_models = (json.dumps(models, ensure_ascii=False) if models is not None else (row[0] if row else None))
                    conn.execute(
                        "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models) "
                        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, "
                        "name=COALESCE(excluded.name, organizations.name), cost_center=COALESCE(excluded.cost_center, organizations.cost_center), "
                        "contact_name=COALESCE(excluded.contact_name, organizations.contact_name), "
                        "contact_email=COALESCE(excluded.contact_email, organizations.contact_email), models=excluded.models",
                        (
                            op.get("id"), op.get("tenant_id") or "t1", op.get("kind"), 1 if op.get("enabled") else 0,
                            op.get("name"), op.get("cost_center"), op.get("contact_name"), op.get("contact_email"),
                            stored_models,
                        ),
                    )
                elif name == "quota.upsert":
                    reg.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, "
                        "rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(scope_kind, scope_id) DO UPDATE SET "
                        "period=excluded.period, max_amount_micros=excluded.max_amount_micros, max_tokens=excluded.max_tokens, "
                        "max_requests=excluded.max_requests, rpm=excluded.rpm, tpm=excluded.tpm, concurrency=excluded.concurrency, "
                        "limit_mode=excluded.limit_mode, overage_action=excluded.overage_action, reason=excluded.reason",
                        (
                            op.get("scope_kind"), op.get("scope_id"), op.get("period") or "month",
                            op.get("max_amount_micros"), op.get("max_tokens"), op.get("max_requests"),
                            op.get("rpm"), op.get("tpm"), op.get("concurrency"),
                            op.get("limit_mode") or "soft", op.get("overage_action") or "alert",
                            op.get("reason") or "", doc.get("actor") or "root", "2027-01-01T00:00:00Z",
                        ),
                    )
                elif name == "quota.remove":
                    reg.execute(
                        "DELETE FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
                        (op.get("scope_kind"), op.get("scope_id")),
                    )
            conn.commit()
            reg.commit()
        finally:
            conn.close()
            reg.close()

    @staticmethod
    def _reload_required(doc: dict) -> bool:
        for op in doc.get("ops") or []:
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or "")
            if name in ("quota.upsert", "quota.remove"):
                if str(op.get("scope_kind") or "") not in ("org", "key"):
                    return True
            elif name.startswith("org."):
                continue
            else:
                return True
        return False

    def _quota_row(self, scope_kind: str, scope_id: str) -> dict | None:
        rows = _rows(
            self.registry,
            "SELECT * FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope_kind, scope_id),
        )
        return rows[0] if rows else None

    def _org_row(self, org_id: str) -> dict | None:
        rows = _rows(self.keys, "SELECT * FROM organizations WHERE id = ?", (org_id,))
        return rows[0] if rows else None

    async def _plan(self, op: dict, reason: str = "测试 140", form: dict | None = None):
        payload: dict = {"ops": [op], "reason": reason}
        if form is not None:
            payload["form"] = form
        return await self.client.post("/api/change/plan", json=payload)

    async def _reauth(self, token: str, password: str):
        return await self.client.post("/api/auth/reauth", json={"change_token": token, "password": password})

    async def _apply(self, token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else None
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    async def _apply_quota_op(self, op: dict) -> tuple[httpx.Response, dict]:
        plan = await self._plan(op)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        token = body["change_token"]
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        applied = await self._apply(token, issued.json()["reauth_token"])
        return applied, body

    # ── AC-1 ───────────────────────────────────────────────────────────────

    async def test_ac1_page_and_chat_org_models_plan_apply_keep_fields_cancel_zero_change_no_reload(self):
        self._as("root")
        before = self._org_row("org-a")
        keep = {
            "op": "org.upsert",
            "id": "org-a",
            "kind": "internal",
            "enabled": True,
            "name": "研发部",
            "cost_center": "CC-1001",
            "contact_name": "张三（测试联系人）",
            "contact_email": "owner-140@example.com",
            "models": ["m-alpha", "m-beta"],
        }
        plan = await self._plan(keep)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        self.assertFalse(body["report"]["reload_required"], "身份库组织模型上限写入免重载")
        token = body["change_token"]
        self.assertTrue(token)
        self.assertEqual(len(self.admin_calls), 1)
        sent = self.admin_calls[0]["doc"]["ops"][0]
        self.assertEqual(sent["models"], ["m-alpha", "m-beta"])
        self.assertEqual(sent["tenant_id"], "t1")
        # 取消：不应用、不重载、零变化
        main._plans.pop(token, None)
        applied_bad = await self._apply(token)
        self.assertEqual(applied_bad.status_code, 422)
        self.assertEqual(len(self.admin_calls), 1)
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertEqual(self._org_row("org-a"), before, "取消预览零变化")

        # 正式应用：落库模型名单，其他字段不变
        plan2 = await self._plan(keep)
        token2 = plan2.json()["change_token"]
        applied = await self._apply(token2)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertFalse(applied.json()["reload"]["called"])
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        after = self._org_row("org-a")
        self.assertEqual(after["models"], '["m-alpha", "m-beta"]')
        for key in ("name", "kind", "tenant_id", "cost_center", "contact_name", "contact_email"):
            self.assertEqual(after[key], before[key], f"改模型上限不影响 {key}")

        # 新建组织同时设置模型上限成功
        created = {
            "op": "org.upsert", "id": "org-new-140", "kind": "internal", "enabled": True,
            "name": "新组织 140", "cost_center": "CC-140", "models": ["m-alpha"],
        }
        plan_new = await self._plan(created)
        self.assertEqual(plan_new.status_code, 200, plan_new.text)
        self.assertTrue(plan_new.json()["report"]["ok"])
        applied_new = await self._apply(plan_new.json()["change_token"])
        self.assertEqual(applied_new.status_code, 200, applied_new.text)
        new_row = self._org_row("org-new-140")
        self.assertIsNotNone(new_row)
        self.assertEqual(new_row["models"], '["m-alpha"]')

        # 清空模型上限：空名单落库为 []（不再额外限制）
        cleared = {**keep, "models": []}
        plan_clear = await self._plan(cleared)
        applied_clear = await self._apply(plan_clear.json()["change_token"])
        self.assertEqual(applied_clear.status_code, 200, applied_clear.text)
        self.assertEqual(self._org_row("org-a")["models"], "[]")
        # 保留：不带 models 字段时文档不带 models，由网关保留原值
        no_models = {key: value for key, value in keep.items() if key != "models"}
        plan_keep = await self._plan(no_models)
        self.assertNotIn("models", self.admin_calls[-1]["doc"]["ops"][0])
        self.assertEqual(plan_keep.status_code, 200, plan_keep.text)
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        # 审计文档无敏感字段
        raw = json.dumps(self.admin_calls, ensure_ascii=False)
        for forbidden in ("password", "key_hash", "reauth_token", "secret"):
            self.assertNotIn(forbidden, raw)

    async def test_ac1_org_models_form_route_validate_and_nonexistent_model_preview_rejected(self):
        self._as("root")
        spec = await self.client.get("/api/forms/org_upsert")
        self.assertEqual(spec.status_code, 200, spec.text)
        fields = {field["name"]: field for field in spec.json()["fields"]}
        self.assertIn("models", fields)
        valid = {
            "id": "org-new-140", "kind": "internal", "enabled": "true",
            "name": "新组织", "cost_center": "CC-1", "models": "m-alpha, m-beta",
        }
        ok = await self.client.post("/api/forms/validate", json={"kind": "org_upsert", "values": valid})
        self.assertEqual(ok.status_code, 200, ok.text)
        bad = await self.client.post(
            "/api/forms/validate", json={"kind": "org_upsert", "values": {**valid, "models": "bad model"}}
        )
        self.assertEqual(bad.status_code, 422, bad.text)
        body = bad.json()
        self.assertEqual(body.get("error"), "form_validation_failed")
        self.assertIn("models", {item.get("field") for item in body.get("errors", [])})

        # 与 /api/change/plan 声明的 form 校验一致
        plan_bad_form = await self._plan(
            {"op": "org.upsert"}, form={"kind": "org_upsert", "values": {**valid, "models": "bad model"}}
        )
        self.assertEqual(plan_bad_form.status_code, 422, plan_bad_form.text)
        self.assertIn("models", {item.get("field") for item in plan_bad_form.json().get("errors", [])})
        self.assertEqual(self.admin_calls, [])

        # 不存在的模型在预览拒绝、提示可用模型不存在、零令牌零落库
        before = self._org_row("org-a")
        missing_model = {
            "op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True,
            "name": "研发部", "cost_center": "CC-1001",
            "contact_name": "张三（测试联系人）", "contact_email": "owner-140@example.com",
            "models": ["m-alpha", "m-missing"],
        }
        rejected = await self._plan(missing_model)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        rb = rejected.json()
        self.assertEqual(rb.get("error"), "change_document_rejected")
        self.assertIn("可用模型不存在", rb.get("detail") or "")
        self.assertIn("m-missing", rb.get("detail") or "")
        self.assertIsNone(rb.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self.admin_calls, [], "被拒绝的预览不得进入网关")
        self.assertEqual(self._org_row("org-a"), before, "零变化")

    # ── AC-2 ───────────────────────────────────────────────────────────────

    async def test_ac2_org_budget_usd_apply_modify_widen_remove_refill_and_blank_zero_minus_semantics(self):
        self._as("root")
        set_op = {
            "op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "day",
            "max_requests": 100, "max_tokens": 200_000, "max_amount_micros": 12_500_000,
            "rpm": 30, "tpm": 3000, "concurrency": 4, "limit_mode": "hard", "overage_action": "reject",
            "reason": "组织日预算",
        }
        applied, plan_body = await self._apply_quota_op(set_op)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertFalse(applied.json()["reload"]["called"], "组织层配额应用后不触发重载")
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertEqual(plan_body["confirm"]["reload"], "不需要重载", "确认卡重载行对组织配额显示不需要重载")
        row = self._quota_row("org", "org-a")
        self.assertEqual(
            (row["period"], row["max_requests"], row["max_tokens"], row["max_amount_micros"], row["rpm"], row["concurrency"]),
            ("day", 100, 200_000, 12_500_000, 30, 4),
        )
        self.assertEqual((row["limit_mode"], row["overage_action"], row["reason"]), ("hard", "reject", "组织日预算"))
        self.assertEqual(self.record_reload.await_count, 0, "不写重载审计")

        # 修改并放宽金额与上限（仍不低于下层团队 50 / 1_000_000）
        modify = {**set_op, "max_requests": 120, "max_amount_micros": 20_000_000, "reason": "放宽预算"}
        applied2, body2 = await self._apply_quota_op(modify)
        self.assertEqual(applied2.status_code, 200, applied2.text)
        self.assertEqual(body2["confirm"]["reload"], "不需要重载")
        row2 = self._quota_row("org", "org-a")
        self.assertEqual((row2["max_requests"], row2["max_amount_micros"], row2["reason"]), (120, 20_000_000, "放宽预算"))
        self.assertEqual(self.record_reload.await_count, 0)

        # 移除组织预算：删除策略，不重载
        remove = {"op": "quota.remove", "scope_kind": "org", "scope_id": "org-a"}
        applied3, body3 = await self._apply_quota_op(remove)
        self.assertEqual(applied3.status_code, 200, applied3.text)
        self.assertFalse(applied3.json()["reload"]["called"])
        self.assertEqual(body3["confirm"]["reload"], "不需要重载")
        self.assertIsNone(self._quota_row("org", "org-a"))
        self.assertEqual(self.record_reload.await_count, 0)

        # 留空 = 不设组织层限制（值为 NULL），0 = 禁止，-1 = 不限（用无下级策略的对照组织 org-b）
        blank_zero = {
            "op": "quota.upsert", "scope_kind": "org", "scope_id": "org-b", "period": "day",
            "max_requests": 0, "max_amount_micros": -1, "limit_mode": "hard", "overage_action": "reject",
        }
        applied4, _ = await self._apply_quota_op(blank_zero)
        self.assertEqual(applied4.status_code, 200, applied4.text)
        row3 = self._quota_row("org", "org-b")
        self.assertEqual(row3["max_requests"], 0)
        self.assertEqual(row3["max_amount_micros"], -1)
        self.assertIsNone(row3["max_tokens"], "留空的维度落库为 NULL（组织层不设限制）")
        self.assertIsNone(row3["rpm"])
        # 页面/对话表单验收留空：validate 通过（不为必填）
        self.assertEqual(
            chat_write.validate_values(
                "quota_upsert",
                {"scope_kind": "org", "scope_id": "org-a", "period": "day", "max_requests": "0", "max_amount": "-1"},
            ),
            [],
        )
        removed_b = await self._apply_quota_op({"op": "quota.remove", "scope_kind": "org", "scope_id": "org-b"})
        self.assertEqual(removed_b[0].status_code, 200, removed_b[0].text)
        self.assertIsNone(self._quota_row("org", "org-b"))

        # 取消：不落库、不重载
        cancel_plan = await self._plan(set_op)
        token = cancel_plan.json()["change_token"]
        main._plans.pop(token, None)
        self.assertEqual((await self._apply(token)).status_code, 422)
        self.assertIsNone(self._quota_row("org", "org-a"), "取消零变化")
        self.assertEqual(self.record_reload.await_count, 0)

    async def test_ac2_org_budget_invalid_amount_and_hierarchy_conflict_zero_change(self):
        self._as("root")
        before_org = self._quota_row("org", "org-a")
        before_team = self._quota_row("team", "tm-a")

        invalid_form = await self._plan(
            {"op": "quota.upsert"},
            form={
                "kind": "quota_upsert",
                "values": {"scope_kind": "org", "scope_id": "org-a", "period": "month", "max_amount": "1.0000001"},
            },
        )
        self.assertEqual(invalid_form.status_code, 422, invalid_form.text)
        self.assertEqual(invalid_form.json().get("error"), "form_validation_failed")
        self.assertIn("max_amount", {item.get("field") for item in invalid_form.json().get("errors", [])})
        self.assertEqual(self.admin_calls, [])

        legacy_form = await self._plan(
            {"op": "quota.upsert"},
            form={
                "kind": "quota_upsert",
                "values": {"scope_kind": "org", "scope_id": "org-a", "max_amount_micros": "5000000"},
            },
        )
        self.assertEqual(legacy_form.status_code, 422, legacy_form.text)
        self.assertIn("max_amount_micros", {item.get("field") for item in legacy_form.json().get("errors", [])})

        # 层级冲突：降低组织请求上限与金额上限，预览拒绝并点名下层团队与双方数值
        for op, label, lower, higher in (
            ({"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 40}, "请求上限", "50", "40"),
            ({"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_amount_micros": 500_000}, "金额上限", "1000000", "500000"),
        ):
            with self.subTest(label=label):
                denied = await self._plan(op)
                self.assertEqual(denied.status_code, 422, denied.text)
                body = denied.json()
                self.assertEqual(body.get("error"), "change_document_rejected")
                detail = body.get("detail") or ""
                self.assertIn(label, detail)
                self.assertIn("tm-a", detail)
                self.assertIn(lower, detail)
                self.assertIn(higher, detail)
                self.assertNotIn("max_requests", detail)
                self.assertNotIn("max_amount_micros", detail)
                self.assertIsNone(body.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self.admin_calls, [], "被拒的层级冲突不得进入网关")
        self.assertEqual(self._quota_row("org", "org-a"), before_org, "被拒零变化")
        self.assertEqual(self._quota_row("team", "tm-a"), before_team, "下层原配置不变")

    async def test_ac2_org_budget_reauth_missing_or_wrong_zero_change_correct_once(self):
        self._as("root")
        before = self._quota_row("org", "org-a")
        op = {
            "op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month",
            "max_requests": 80, "max_amount_micros": 3_000_000, "limit_mode": "hard",
            "overage_action": "reject", "reason": "二次验证测试",
        }
        plan = await self._plan(op)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["quota.upsert"])
        token = body["change_token"]
        self.assertEqual(self.admin_calls, [{"doc": mock.ANY, "plan_only": True}])
        self.assertEqual(self._quota_row("org", "org-a"), before)

        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json().get("error"), "reauth_required")
        self.assertEqual(self._quota_row("org", "org-a"), before, "缺二次验证零变化")
        self.assertEqual(len(self.admin_calls), 1)

        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json().get("error"), "invalid_credentials")
        self.assertNotIn(PASSWORD, wrong.text)
        self.assertNotIn(WRONG_PASSWORD, wrong.text)
        self.assertEqual(self._quota_row("org", "org-a"), before, "错二次验证零变化")

        forged = await self._apply(token, "forged-reauth-token-140")
        self.assertEqual(forged.status_code, 403, forged.text)
        self.assertEqual(forged.json().get("error"), "reauth_invalid")
        self.assertEqual(self._quota_row("org", "org-a"), before)
        self.assertEqual(len(self.admin_calls), 1)

        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        self.assertNotIn(PASSWORD, issued.text)
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(proof, applied.text)
        self.assertFalse(applied.json()["reload"]["called"])
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        row = self._quota_row("org", "org-a")
        self.assertEqual((row["max_requests"], row["max_amount_micros"], row["limit_mode"], row["overage_action"]), (80, 3_000_000, "hard", "reject"))
        apply_calls = [call for call in self.admin_calls if not call["plan_only"]]
        self.assertEqual(len(apply_calls), 1, "正确二次验证后只落库一次")
        self.assertEqual(apply_calls[0]["doc"]["actor"], self.accounts["root"])
        self.assertEqual(apply_calls[0]["doc"]["ops"][0]["scope_id"], "org-a")
        audit_raw = json.dumps(apply_calls, ensure_ascii=False)
        for forbidden in ("password", "reauth_token", "key_hash", "secret"):
            self.assertNotIn(forbidden, audit_raw, "审计文档不得包含凭据字段")

        replay = await self._apply(token, proof)
        self.assertIn(replay.status_code, (403, 422), replay.text)
        self.assertEqual(len([call for call in self.admin_calls if not call["plan_only"]]), 1)

    async def test_ac2_org_budget_nonexistent_or_disabled_org_and_missing_object_rejected_zero_change(self):
        self._as("root")
        before = _rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id")
        for op, needle in (
            ({"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-missing", "max_requests": 10}, "不存在"),
            ({"op": "quota.remove", "scope_kind": "org", "scope_id": "org-missing"}, "不存在"),
            ({"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-off", "max_requests": 10}, "已停用"),
            ({"op": "quota.remove", "scope_kind": "org", "scope_id": "org-off"}, "已停用"),
        ):
            with self.subTest(op=op):
                denied = await self._plan(op)
                self.assertEqual(denied.status_code, 422, denied.text)
                detail = denied.json().get("detail") or ""
                self.assertIn(needle, detail)
                self.assertIn(op["scope_id"], detail)
                self.assertIsNone(denied.json().get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self.admin_calls, [])
        self.assertEqual(_rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"), before)

    # ── AC-3 管理面共用链路 ─────────────────────────────────────────────────

    async def test_ac3_change_apply_reload_only_for_other_scope_quota_reports(self):
        self._as("root")
        # 组织与密钥两类：确认卡重载行不需要重载、不调用重载接口、不写重载审计
        for op in (
            {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 60},
            {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k1", "period": "month", "max_requests": 10},
            {"op": "quota.remove", "scope_kind": "key", "scope_id": "k1"},
        ):
            with self.subTest(scope=op["scope_kind"], op=op["op"]):
                self.gateway_reload.reset_mock()
                self.record_reload.reset_mock()
                applied, plan_body = await self._apply_quota_op(op)
                self.assertEqual(applied.status_code, 200, applied.text)
                self.assertFalse(plan_body["report"]["reload_required"])
                self.assertEqual(plan_body["confirm"]["reload"], "不需要重载")
                self.assertFalse(applied.json()["reload"]["called"])
                self.assertEqual(self.gateway_reload.await_count, 0)
                self.assertEqual(self.record_reload.await_count, 0)
        # 其他作用域仍按快照+重载：需要重载、调用重载、写重载审计
        self.gateway_reload.reset_mock()
        self.record_reload.reset_mock()
        applied, plan_body = await self._apply_quota_op(
            {"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "period": "month", "max_requests": 50}
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertTrue(plan_body["report"]["reload_required"])
        self.assertEqual(plan_body["confirm"]["reload"], "需要，应用后会自动重载")
        self.assertTrue(applied.json()["reload"]["called"])
        self.assertEqual(self.gateway_reload.await_count, 1)
        self.assertEqual(self.record_reload.await_count, 1)

    # ── AC-4 ───────────────────────────────────────────────────────────────

    async def test_ac4_no_identity_write_no_models_entry_direct_403_zero_change(self):
        before = self._org_row("org-a")
        no_identity = ("ops", "cost", "readonly", "orgadmin", "orgmember")
        for login in no_identity:
            self._as(login)
            with self.subTest(login=login):
                denied = await self._plan(
                    {"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "models": ["m-beta"]}
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                body = denied.json()
                self.assertEqual(body.get("error"), "forbidden")
                self.assertEqual(body.get("action"), "identity.write")
                spec = await self.client.get("/api/forms/org_upsert")
                self.assertEqual(spec.status_code, 403, spec.text)
                self.assertEqual(spec.json().get("action"), "identity.write")
                self.assertFalse(perm.evaluate(self.roles[self.accounts[login]], "identity.write").allowed)
                self.assertEqual(self.admin_calls, [], "无权限不得进入网关")
                self.assertEqual(self._org_row("org-a"), before, "无权限零变化")
        self.assertEqual(main._plans, {})

    async def test_ac4_no_quota_write_no_org_budget_entry_direct_403_zero_change(self):
        before = self._quota_row("org", "org-a")
        no_quota = ("ops", "readonly", "orgadmin", "orgmember")
        for login in no_quota:
            self._as(login)
            with self.subTest(login=login):
                for op in (
                    {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "max_requests": 10},
                    {"op": "quota.remove", "scope_kind": "org", "scope_id": "org-a"},
                ):
                    denied = await self._plan(op)
                    self.assertEqual(denied.status_code, 403, denied.text)
                    body = denied.json()
                    self.assertEqual(body.get("error"), "forbidden")
                    self.assertEqual(body.get("action"), "quota.write")
                for kind in ("quota_upsert", "quota_remove"):
                    spec = await self.client.get("/api/forms/" + kind)
                    self.assertEqual(spec.status_code, 403, spec.text)
                    self.assertEqual(spec.json().get("action"), "quota.write")
                self.assertFalse(perm.evaluate(self.roles[self.accounts[login]], "quota.write").allowed)
                self.assertEqual(self.admin_calls, [])
                self.assertEqual(self._quota_row("org", "org-a"), before)
        self.assertEqual(main._plans, {})
        # 成本管理员既有配额写权限保留（不作为 AC-4 负向断言）
        self._as("cost")
        allowed = await self._plan(
            {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "max_requests": 100}
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)

    async def test_ac4_bound_org_admin_sees_bound_org_only_cross_org_read_404_write_403(self):
        self._as("orgadmin")
        listed = await self.client.get("/api/organizations")
        self.assertEqual(listed.status_code, 200, listed.text)
        ids = [row["id"] for row in listed.json()["organizations"]]
        self.assertIn("org-a", ids)
        self.assertNotIn("org-b", ids, "绑定组织管理员只能看到绑定组织")
        cross = await self.client.get("/api/organizations/org-b")
        self.assertEqual(cross.status_code, 404, cross.text)
        bound = await self.client.get("/api/organizations/org-a")
        self.assertEqual(bound.status_code, 200, bound.text)

        quotas = await self.client.get("/api/quotas")
        self.assertEqual(quotas.status_code, 200, quotas.text)
        scoped = [(p["scope_kind"], p["scope_id"]) for p in quotas.json()["policies"]]
        self.assertIn(("org", "org-a"), scoped)
        self.assertNotIn(("org", "org-b"), scoped, "配额读按绑定范围裁剪")

        before_a = self._org_row("org-a")
        before_b = self._org_row("org-b")
        for op in (
            {"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "models": ["m-beta"]},
            {"op": "org.upsert", "id": "org-b", "kind": "external", "enabled": True, "models": ["m-beta"]},
            {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-b", "max_requests": 10},
        ):
            with self.subTest(op=op):
                denied = await self._plan(op)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "forbidden")
        self.assertEqual(self.admin_calls, [])
        self.assertEqual(self._org_row("org-a"), before_a, "跨组织/无权限写零变化")
        self.assertEqual(self._org_row("org-b"), before_b, "跨组织写零变化")


if __name__ == "__main__":
    unittest.main()
