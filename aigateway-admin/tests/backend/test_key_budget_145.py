"""议题 #145 密钥预算限额配置与生效：测试方案配套单测（先失败；只写测试不改实现）。

覆盖：
- AC-1：密钥配额页面设置/修改/放宽/清空（美元金额、6 位小数、0 / -1 / 0.00 零值口径、非法拒绝）、
  层级冲突（项目/团队/团队成员/用户/Agent/组织，中文字段与双方数值）、应用后不调用 /admin/reload
  且不写重载审计、确认卡显示不需要重载、幂等重放保留计划算出的 reload_required、列表摘要读取
  /api/quotas 只按会话与 filter_quotas_for_scope 裁剪；写入只动 quota_policies、不误清空密钥其他字段。
- AC-2：对话密钥配额表单只认 max_amount 美元、非空旧字段 max_amount_micros 显式拒绝、预填现有策略
  全部字段、清空字段回继承、移除用 quota_remove、两线同一操作；A2UI 配额表金额美元并追加
  「已用」「百分比」列且 list_quotas 字段不变；list_quotas 与 /api/quotas 同源。
- AC-3：不存在/已停用密钥、缺失上级对象（upsert 拒绝 / remove 允许清理孤儿）、超上级（含 team_member）、
  非法数值、旧身份库缺表缺列只拦密钥配额、旧登记库缺配额表拒绝；quota.write 权限拒绝与跨范围拒绝零变化；
  缺/错/跨计划/正确二次验证与取消零变化；成功审计无敏感信息。
- AC-4：密钥页入口按 quota.write / key.write 分权（前端源码断言）；不误清空其他配置。

夹具全部用临时 SQLite（TemporaryDirectory 自清）与明显测试哨兵，不读 `.local/` 或 `keys/`；
时间只用相对当前时刻生成；断言不硬编码易漂移的全局计数；共享配额契约按 #140 主文档验证，
本文件保留密钥作用域的独立验证。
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
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.prefills import v12_prefills as v12
from server.chat.validation import validate_detailed
from server.core.v12_schema import V12_SCHEMA_SQL
from server.system import catalog_governance as governance

PASSWORD = "StrongPassw0rd!-145"
WRONG_PASSWORD = "StrongPassw0rd!-145-wrong"
PLAIN_SENTINEL = "agw-145-plaintext-sentinel-do-not-leak"
KEY_HASH_SENTINEL = "hash-sentinel-145"

SCOPES_ZH = ("组织", "团队", "团队成员", "项目", "用户", "密钥", "Agent")
QUOTA_LIST_KEYS = {
    "scope_kind", "scope_id", "period", "max_requests", "max_tokens", "max_amount_micros",
    "rpm", "tpm", "concurrency", "limit_mode", "overage_action", "used_percent",
    "remaining", "over_by", "usage",
}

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
    default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT,
    expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
    blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
    user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
    is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
);
INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
    VALUES ('org-a', 't1', 'internal', 1, '研发部', 'CC-1001', '张三（测试联系人）', 'owner-145@example.com', '["m-alpha"]');
INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
    VALUES ('org-b', 't1', 'external', 1, '合作方', 'CC-2002', NULL, NULL, NULL);
INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
    VALUES ('org-off', 't1', 'external', 0, '已停用组织', '', NULL, NULL, NULL);
INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
    VALUES ('u1', 't1', 'internal', 'alice', 'Alice', 1, 'active');
INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
    VALUES ('u2', 't1', 'internal', 'bob', 'Bob', 1, 'active');
INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
    VALUES ('u-off', 't1', 'internal', 'carol', 'Carol', 0, 'disabled');
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
    VALUES ('u1', 'org-a', 'org_admin', 1);
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
    VALUES ('u2', 'org-a', 'org_member', 1);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-a', 't1', 'org-a', '团队 A', NULL, NULL, 1, NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-b', 't1', 'org-b', '团队 B', NULL, NULL, 1, NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-off', 't1', 'org-a', '停用团队', NULL, NULL, 0, NULL);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', 'u1', 'admin', 1);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', 'u2', 'user', 1);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-a', 't1', 'tm-a', NULL, '项目 A', NULL, 1, NULL);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-b', 't1', 'tm-b', NULL, '项目 B', NULL, 1, NULL);
INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('agent-a', 't1', 'Agent A', 1, 0);
INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('agent-off', 't1', 'Agent Off', 0, 0);
INSERT INTO dictionary_entries VALUES ('application', 'app1', 't1', '应用一', 1);
INSERT INTO dictionary_entries VALUES ('tool', 'tool1', 't1', '工具一', 1);
"""

def _keys_seed_sql() -> str:
    """运行时单锚点生成到期/过期时间，避免模块加载固化日期与贴近周期阈值（#469 时间假设检查）。"""
    anchor = datetime.now(timezone.utc)
    future = (anchor + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    past = (anchor - timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _KEYS_SEED_TEMPLATE.replace("__FUTURE__", future).replace("__PAST__", past)

# k-full：同时带齐归属、默认归属、到期、可用模型、别名、备注，用于 AC-4 不误清空与层级校验。
_KEYS_SEED_TEMPLATE = f"""
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id,
    expires_at, key_prefix, created_at, note, allowed_models, blocked, key_alias,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account, metadata)
VALUES ('k-full', 't1', '{KEY_HASH_SENTINEL}-full', 1, 'p-a', 'app1', 'tool1',
    '__FUTURE__', 'agw-145f', '2026-12-01T00:00:00Z', '备注-哨兵-145', '["m-alpha"]', 0, '生产密钥-145',
    'u1', 'org-a', 'tm-a', 'p-a', 'agent-a', 0, '{{"note":"sentinel-145"}}');
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id,
    expires_at, key_prefix, created_at, note, allowed_models, blocked, key_alias,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account, metadata)
VALUES ('k-parent', 't1', '{KEY_HASH_SENTINEL}-parent', 1, NULL, NULL, NULL,
    NULL, 'agw-145p', '2026-12-01T00:00:00Z', '层级父链密钥', NULL, 0, NULL,
    'u1', 'org-a', 'tm-a', 'p-a', 'agent-a', 0, NULL);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, blocked, key_alias,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-disabled', 't1', '{KEY_HASH_SENTINEL}-off', 0, 'agw-145d', 0, NULL,
    'u1', 'org-a', 'tm-a', 'p-a', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, blocked,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-blocked', 't1', '{KEY_HASH_SENTINEL}-blocked', 1, 'agw-145b', 1,
    'u1', 'org-a', 'tm-a', 'p-a', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-expired', 't1', '{KEY_HASH_SENTINEL}-expired', 1, 'agw-145e', '__PAST__',
    'u1', 'org-a', 'tm-a', 'p-a', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-orphan-project', 't1', '{KEY_HASH_SENTINEL}-op', 1, 'agw-145op',
    NULL, NULL, NULL, 'p-missing', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-orphan-team', 't1', '{KEY_HASH_SENTINEL}-ot', 1, 'agw-145ot',
    NULL, 'org-a', 'tm-missing', NULL, NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-orphan-user', 't1', '{KEY_HASH_SENTINEL}-ou', 1, 'agw-145ou',
    'u-missing', NULL, NULL, NULL, NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-orphan-agent', 't1', '{KEY_HASH_SENTINEL}-oa', 1, 'agw-145oa',
    NULL, NULL, NULL, NULL, 'agent-missing', 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-orphan-org', 't1', '{KEY_HASH_SENTINEL}-oo', 1, 'agw-145oo',
    NULL, 'org-missing', NULL, NULL, NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-other-org', 't1', '{KEY_HASH_SENTINEL}-other', 1, 'agw-145x',
    NULL, 'org-b', 'tm-b', 'p-b', NULL, 0);
"""

# 各级父层上限按层级递减，供合法设置/层级校验使用；具体冲突测试会重写策略表。
SEED_QUOTA_SQL = (
    "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, "
    "rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) VALUES "
    "('org', 'org-a', 'month', 50000000, 1000000, 1000, 100, 1000, 10, 'soft', 'alert', '组织上限-145', 'root', '2026-12-01T00:00:00Z'),"
    "('org', 'org-b', 'month', 9000000, 200000, 200, 20, 200, 2, 'hard', 'reject', '对照组织', 'root', '2026-12-01T00:00:00Z'),"
    "('team', 'tm-a', 'month', 40000000, 800000, 800, 80, 800, 8, 'soft', 'alert', '团队上限-145', 'root', '2026-12-01T00:00:00Z'),"
    "('team_member', 'tm-a:u1', 'month', 20000000, 500000, 500, 50, 500, 5, 'soft', 'alert', '团队成员上限-145', 'root', '2026-12-01T00:00:00Z'),"
    "('project', 'p-a', 'month', 15000000, 400000, 400, 40, 400, 4, 'soft', 'alert', '项目上限-145', 'root', '2026-12-01T00:00:00Z'),"
    "('user', 'u1', 'month', 10000000, 300000, 300, 30, 300, 3, 'soft', 'alert', '用户上限-145', 'root', '2026-12-01T00:00:00Z'),"
    "('agent', 'agent-a', 'month', 8000000, 200000, 200, 20, 200, 2, 'soft', 'alert', 'Agent 上限-145', 'root', '2026-12-01T00:00:00Z'),"
    "('key', 'k-full', 'month', 5000000, 100000, 100, 10, 100, 2, 'hard', 'reject', '原始密钥预算-145', 'root', '2026-12-01T00:00:00Z'),"
    "('key', 'k-other-org', 'month', 1000000, 10000, 10, 1, 10, 1, 'soft', 'alert', '对照密钥预算', 'root', '2026-12-01T00:00:00Z')"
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


def _clear_quotas(registry: Path) -> None:
    conn = sqlite3.connect(registry)
    try:
        conn.execute("DELETE FROM quota_policies")
        conn.commit()
    finally:
        conn.close()


def _insert_quota(registry: Path, scope_kind: str, scope_id: str, **fields) -> None:
    columns = ["scope_kind", "scope_id", "period", "limit_mode", "overage_action", "reason"]
    values = [scope_kind, scope_id, fields.pop("period", "month"), fields.pop("limit_mode", "soft"), fields.pop("overage_action", "alert"), fields.pop("reason", "测试策略-145")]
    for key, value in fields.items():
        columns.append(key)
        values.append(value)
    conn = sqlite3.connect(registry)
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO quota_policies ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
            values,
        )
        conn.commit()
    finally:
        conn.close()


def _validation_kw(registry: Path, keys: Path, admin: Path, usage: Path) -> dict:
    return dict(registry_db=str(registry), keys_db=str(keys), admin_db=str(admin), usage_db=str(usage))


class _Base145(unittest.TestCase):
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
        _write_sqlite(self.keys, KEYS_DDL + _keys_seed_sql())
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

    def _kw(self) -> dict:
        return _validation_kw(self.registry, self.keys, self.admin, self.usage)

    def _quota_row(self, scope_kind: str, scope_id: str) -> dict | None:
        rows = _rows(
            self.registry,
            "SELECT * FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope_kind, scope_id),
        )
        return rows[0] if rows else None

    def _key_row(self, key_id: str) -> dict | None:
        rows = _rows(self.keys, "SELECT * FROM virtual_keys WHERE id = ?", (key_id,))
        return rows[0] if rows else None


class KeyQuotaValidation145Tests(_Base145):
    """校验层与对话/表单/A2UI 共享契约的密钥侧验证（不起路由）。"""

    def test_ac1_key_quota_hierarchy_conflicts_each_parent_layer_chinese_message(self):
        kw = self._kw()
        layers = [
            ("project", "p-a", "项目"),
            ("team", "tm-a", "团队"),
            ("team_member", "tm-a:u1", "团队成员"),
            ("user", "u1", "用户"),
            ("agent", "agent-a", "Agent"),
            ("org", "org-a", "组织"),
        ]
        op = {
            "op": "quota.upsert",
            "scope_kind": "key",
            "scope_id": "k-parent",
            "period": "month",
            "max_requests": 60,
            "max_amount_micros": 2_000_000,
        }
        for layer_kind, layer_id, layer_label in layers:
            with self.subTest(layer=layer_kind):
                _clear_quotas(self.registry)
                _insert_quota(
                    self.registry, layer_kind, layer_id,
                    max_requests=50, max_amount_micros=1_000_000,
                )
                before = _rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id")
                message = governance.validate_v12_ops([op], **kw)
                self.assertTrue(message, f"{layer_kind} 层上限 50 应拦住密钥 60")
                self.assertIn("请求上限", message, "冲突文案用中文字段标签")
                self.assertNotIn("max_requests", message, "冲突文案不得保留英文字段名")
                self.assertNotIn("max_amount_micros", message)
                self.assertIn(layer_label, message, f"文案要点名冲突层 {layer_label}")
                self.assertIn(layer_id, message, "文案要点名冲突对象编号")
                self.assertIn("k-parent", message, "文案要点名密钥对象")
                self.assertIn("50", message)
                self.assertIn("60", message)
                self.assertEqual(
                    _rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"),
                    before,
                    "被拒校验零落库、原配置不变",
                )

        # 金额字段同样用中文标签并给双方数值
        _clear_quotas(self.registry)
        _insert_quota(self.registry, "project", "p-a", max_amount_micros=1_000_000)
        amount_message = governance.validate_v12_ops(
            [{
                "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-parent",
                "period": "month", "max_amount_micros": 2_000_000,
            }],
            **kw,
        )
        self.assertTrue(amount_message)
        self.assertIn("金额上限", amount_message)
        self.assertNotIn("max_amount_micros", amount_message)
        self.assertIn("p-a", amount_message)
        self.assertIn("1000000", amount_message)
        self.assertIn("2000000", amount_message)

        # 修改/降低团队成员层配额时，回查挂在它下面的密钥策略
        _clear_quotas(self.registry)
        _insert_quota(self.registry, "team_member", "tm-a:u1", max_requests=80)
        _insert_quota(self.registry, "key", "k-parent", max_requests=60)
        lowered = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_requests": 40}],
            **kw,
        )
        self.assertTrue(lowered, "降低团队成员层上限时密钥策略超过新上限应拒绝")
        self.assertIn("请求上限", lowered)
        self.assertNotIn("max_requests", lowered)
        self.assertIn("k-parent", lowered, "文案要点名下层密钥")
        self.assertIn("tm-a:u1", lowered, "文案要点名团队成员层对象")
        self.assertIn("60", lowered)
        self.assertIn("40", lowered)

    def test_ac1_key_quota_amount_precision_zero_and_invalid_values_rejected(self):
        base = {"scope_kind": "key", "scope_id": "k-full", "period": "month"}
        valid = [
            {"max_amount": ""},
            {"max_amount": None},
            {"max_amount": "-1"},
            {"max_amount": "0"},
            {"max_amount": "0.00"},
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
        for extra in valid:
            with self.subTest(valid=extra):
                self.assertEqual(chat_write.validate_values("quota_upsert", {**base, **extra}), [], extra)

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
                self.assertTrue(chat_write.validate_values("quota_upsert", {**base, **extra}), extra)
        detailed = validate_detailed(
            "quota_upsert", {**base, "max_amount": "1.0000001"}, chat_write.WRITE_KINDS
        )
        self.assertTrue(any(item["field"] == "max_amount" and item["message"] for item in detailed))
        message = " ".join(item["message"] for item in detailed)
        self.assertIn("金额", message)
        self.assertRegex(message, r"美元|6 位小数")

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

    def test_ac2_key_quota_prefill_form_spec_and_propose(self):
        spec = chat_write.WRITE_KINDS["quota_upsert"]
        fields = {field["name"]: field for field in spec["fields"]}
        self.assertIn("max_amount", fields, "对话密钥配额表单金额字段应为 max_amount")
        self.assertNotIn("max_amount_micros", fields, "对话表单不得再暴露 max_amount_micros")
        self.assertIn("max_amount", spec["properties"])
        self.assertNotIn("max_amount_micros", spec["properties"])
        self.assertIn("美元", fields["max_amount"]["label"])
        help_text = str(fields["max_amount"].get("help") or "") + str(fields["max_amount"].get("label") or "")
        self.assertRegex(help_text, r"6 位小数|6位小数|最多 6")
        for scope_zh in SCOPES_ZH:
            self.assertIn(scope_zh, str(spec.get("description") or "") + " " + str(spec.get("summary") or ""))
        combined = str(spec.get("description") or "") + " " + str(spec.get("summary") or "")
        self.assertRegex(combined, r"不需要重载|免重载|立即生效")
        self.assertIn("自动重载", combined)
        remove_spec = chat_write.WRITE_KINDS["quota_remove"]
        remove_combined = str(remove_spec.get("description") or "") + " " + str(remove_spec.get("summary") or "")
        self.assertRegex(remove_combined, r"不需要重载|免重载|立即生效")
        self.assertIn("自动重载", remove_combined)

        values, err = v12.prefill_quota_upsert({"scope_kind": "key", "scope_id": "k-full"})
        self.assertIsNone(err)
        self.assertEqual(
            values,
            {
                "scope_kind": "key",
                "scope_id": "k-full",
                "period": "month",
                "max_amount": "5",
                "max_tokens": "100000",
                "max_requests": "100",
                "rpm": "10",
                "tpm": "100",
                "concurrency": "2",
                "limit_mode": "hard",
                "overage_action": "reject",
                "reason": "原始密钥预算-145",
            },
            "密钥作用域预填应读取现有策略的全部字段，金额按美元文本回填",
        )
        self.assertNotIn("max_amount_micros", values)

        for micros, expected in ((1, "0.000001"), (-1, "-1"), (0, "0"), (None, "")):
            with self.subTest(micros=micros):
                conn = sqlite3.connect(self.registry)
                conn.execute(
                    "UPDATE quota_policies SET max_amount_micros = ? WHERE scope_kind = 'key' AND scope_id = 'k-full'",
                    (micros,),
                )
                conn.commit()
                conn.close()
                got, err = v12.prefill_quota_upsert({"scope_kind": "key", "scope_id": "k-full"})
                self.assertIsNone(err)
                self.assertEqual(got["max_amount"], expected)

        # 上循环最后一项把 max_amount_micros 置为 NULL；复原为 5_000_000 后再验证 propose 回填。
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "UPDATE quota_policies SET max_amount_micros = 5000000 WHERE scope_kind = 'key' AND scope_id = 'k-full'"
        )
        conn.commit()
        conn.close()
        overridden, err = v12.prefill_quota_upsert(
            {"scope_kind": "key", "scope_id": "k-full", "max_amount": "99.5", "period": "day", "reason": "新理由"}
        )
        self.assertIsNone(err)
        self.assertEqual(overridden["max_amount"], "99.5")
        self.assertEqual(overridden["period"], "day")
        self.assertEqual(overridden["reason"], "新理由")
        self.assertEqual(overridden["max_tokens"], "100000", "未显式入参的字段仍取现有策略")
        self.assertEqual(overridden["limit_mode"], "hard")

        none_values, err = v12.prefill_quota_upsert({"scope_kind": "key", "scope_id": "k-new"})
        self.assertIsNone(err)
        self.assertEqual((none_values["scope_kind"], none_values["scope_id"]), ("key", "k-new"))
        self.assertEqual(none_values["period"], "month")
        self.assertEqual(none_values["max_amount"], "")
        self.assertEqual(none_values["limit_mode"], "soft")
        self.assertEqual(none_values["overage_action"], "alert")

        proposed = chat_write.propose("quota_upsert", {"scope_kind": "key", "scope_id": "k-full"})
        self.assertTrue(proposed.get("ok"), proposed)
        form_fields = {field["name"]: field for field in proposed["form"]["fields"]}
        self.assertEqual(form_fields["max_amount"]["value"], "5")
        self.assertNotIn("max_amount_micros", form_fields)
        self.assertEqual(form_fields["max_requests"]["value"], "100")
        remove_prefill, err = v12.prefill_quota_remove({"scope_kind": "key", "scope_id": "k-full"})
        self.assertIsNone(err)
        self.assertEqual(remove_prefill, {"scope_kind": "key", "scope_id": "k-full"})
        remove_proposed = chat_write.propose("quota_remove", {"scope_kind": "key", "scope_id": "k-full"})
        self.assertTrue(remove_proposed.get("ok"), remove_proposed)

    def test_ac2_a2ui_quota_table_usd_used_and_percent_columns_and_list_fields_unchanged(self):
        policies = [
            {
                "scope_kind": "key", "scope_id": "k-null", "period": "month", "max_requests": None,
                "max_tokens": None, "max_amount_micros": None, "rpm": None, "tpm": None,
                "concurrency": None, "limit_mode": "soft", "overage_action": "alert",
                "reason": "继承", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "key", "scope_id": "k-pos", "period": "month", "max_requests": 10,
                "max_tokens": 20, "max_amount_micros": 5_000_000, "rpm": 1, "tpm": 2,
                "concurrency": 1, "limit_mode": "hard", "overage_action": "reject",
                "reason": "密钥预算", "used_percent": 42, "remaining": {}, "over_by": {},
                "usage": {"requests": 7, "tokens": 11, "spent_micros": 1_500_000, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "key", "scope_id": "k-zero", "period": "month", "max_requests": 0,
                "max_tokens": -1, "max_amount_micros": 0, "rpm": None, "tpm": None,
                "concurrency": None, "limit_mode": "soft", "overage_action": "alert",
                "reason": "禁止", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "key", "scope_id": "k-unlimited", "period": "month", "max_requests": -1,
                "max_tokens": -1, "max_amount_micros": -1, "rpm": None, "tpm": None,
                "concurrency": None, "limit_mode": "soft", "overage_action": "alert",
                "reason": "不限", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
            {
                "scope_kind": "key", "scope_id": "k-frac", "period": "month", "max_requests": None,
                "max_tokens": None, "max_amount_micros": 1_234_567_891, "rpm": None, "tpm": None,
                "concurrency": None, "limit_mode": "soft", "overage_action": "alert",
                "reason": "小数", "used_percent": None, "remaining": {}, "over_by": {},
                "usage": {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
            },
        ]
        with mock.patch("server.system.catalog_governance.read_quotas", return_value=policies):
            result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(result["ok"], result)
        self.assertEqual(set(result["policies"][0]), QUOTA_LIST_KEYS, "list_quotas 返回字段不变")
        self.assertEqual(result["policies"][1]["max_amount_micros"], 5_000_000, "金额仍为微单位整数")
        blocks, diag = chat_a2ui.blocks_for_tool("list_quotas", result, "p145")
        self.assertEqual(diag, [])
        table = blocks[0]
        columns = table["columns"]
        for expected in ("范围", "编号", "周期", "请求上限", "令牌上限", "金额上限", "已用", "百分比", "模式"):
            self.assertIn(expected, columns, f"A2UI 配额表应有列 {expected}")
        self.assertIn("已用", columns)
        self.assertIn("百分比", columns)
        by_id = {}
        for row in table["rows"]:
            self.assertEqual(len(row), len(columns), "每行列数应与表头一致")
            record = dict(zip(columns, row))
            by_id[record["编号"]] = record
        self.assertEqual(by_id["k-null"]["金额上限"], "继承")
        self.assertEqual(by_id["k-pos"]["金额上限"], "$5", "正数金额按美元展示")
        self.assertEqual(by_id["k-zero"]["金额上限"], "禁止")
        self.assertEqual(by_id["k-unlimited"]["金额上限"], "不限")
        self.assertEqual(by_id["k-frac"]["金额上限"], "$1,234.567891", "千分位、最多 6 位小数")
        self.assertEqual(by_id["k-pos"]["百分比"], "42%", "百分比取既有 used_percent 展示")
        self.assertEqual(by_id["k-null"]["百分比"], "—")
        used = by_id["k-pos"]["已用"]
        self.assertNotEqual(used, "—", "已用列应展示既有 usage 用量")
        self.assertIn("7", used, "已用列包含请求数")
        self.assertIn("11", used, "已用列包含令牌数")
        self.assertIn("$1.5", used, "已用列金额按美元展示")
        raw = json.dumps(blocks, ensure_ascii=False)
        for leak in (PLAIN_SENTINEL, KEY_HASH_SENTINEL, "password"):
            self.assertNotIn(leak, raw, "A2UI 不展示敏感信息")

    def test_ac3_key_quota_object_parent_and_orphan_validation(self):
        kw = self._kw()
        # 不存在 / 已停用密钥：upsert 与 remove 都拒绝
        for op_name, op in (
            ("upsert", {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-missing", "max_requests": 10}),
            ("remove", {"op": "quota.remove", "scope_kind": "key", "scope_id": "k-missing"}),
        ):
            with self.subTest(kind="missing", op=op_name):
                message = governance.validate_v12_ops([op], **kw)
                self.assertTrue(message)
                self.assertIn("不存在", message)
                self.assertIn("k-missing", message)
        _clear_quotas(self.registry)
        _insert_quota(self.registry, "org", "org-a", max_requests=1000)
        for op_name, op in (
            ("upsert", {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-disabled", "max_requests": 10}),
            ("remove", {"op": "quota.remove", "scope_kind": "key", "scope_id": "k-disabled"}),
        ):
            with self.subTest(kind="disabled", op=op_name):
                message = governance.validate_v12_ops([op], **kw)
                self.assertTrue(message, "已停用密钥的配额 upsert/remove 都应拒绝")
                self.assertIn("已停用", message)
                self.assertIn("k-disabled", message)

        # 被封禁 / 已过期但启用中的密钥仍允许配置配额
        for key_id in ("k-blocked", "k-expired"):
            with self.subTest(allowed=key_id):
                self.assertIsNone(
                    governance.validate_v12_ops(
                        [{"op": "quota.upsert", "scope_kind": "key", "scope_id": key_id, "period": "month", "max_requests": 10}],
                        **kw,
                    ),
                    f"{key_id} 只是请求被拒，仍允许配置配额",
                )

        # 缺失上级对象：密钥引用的项目/团队/用户/Agent/组织不存在时 upsert 拒绝
        for key_id, label, missing_id in (
            ("k-orphan-project", "项目", "p-missing"),
            ("k-orphan-team", "团队", "tm-missing"),
            ("k-orphan-user", "用户", "u-missing"),
            ("k-orphan-agent", "Agent", "agent-missing"),
            ("k-orphan-org", "组织", "org-missing"),
        ):
            with self.subTest(orphan=key_id):
                message = governance.validate_v12_ops(
                    [{"op": "quota.upsert", "scope_kind": "key", "scope_id": key_id, "period": "month", "max_requests": 10}],
                    **kw,
                )
                self.assertTrue(message, f"{key_id} 的上级{label}不存在时 upsert 应在预览拒绝")
                self.assertIn("上级", message)
                self.assertIn(label, message)
                self.assertIn("不存在", message)
                self.assertIn(missing_id, message)
        # 缺失上级对象但密钥存在且未停用：remove 允许清理孤儿策略
        for key_id in ("k-orphan-project", "k-orphan-org"):
            with self.subTest(orphan_remove=key_id):
                self.assertIsNone(
                    governance.validate_v12_ops(
                        [{"op": "quota.remove", "scope_kind": "key", "scope_id": key_id}], **kw
                    ),
                    "密钥存在且未停用时 remove 允许清理孤儿策略",
                )
        # 上级已停用不阻断配置（密钥请求由既有身份链拒绝）
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
            "VALUES ('k-off-parent', 't1', ?, 1, 'u-off', 'org-off', 'tm-off', NULL, 'agent-off', 0)",
            (KEY_HASH_SENTINEL + "-off-parent",),
        )
        conn.commit()
        conn.close()
        self.assertIsNone(
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-off-parent", "period": "month", "max_requests": 10}],
                **kw,
            )
        )

    def test_ac3_old_identity_db_missing_tables_or_columns_rejects_key_quota_only(self):
        kw = self._kw()
        # 缺表：身份库缺 team_memberships
        old_table = Path(self.tmp.name) / "old-no-team-memberships.db"
        _write_sqlite(old_table, KEYS_DDL + _keys_seed_sql())
        conn = sqlite3.connect(old_table)
        conn.execute("DROP TABLE team_memberships")
        conn.commit()
        conn.close()
        # 缺列：virtual_keys 缺 agent_id 归属列
        old_col = Path(self.tmp.name) / "old-no-agent-col.db"
        _write_sqlite(old_col, KEYS_DDL + _keys_seed_sql())
        conn = sqlite3.connect(old_col)
        conn.execute("ALTER TABLE virtual_keys DROP COLUMN agent_id")
        conn.commit()
        conn.close()

        for label, old_keys, needle in (
            ("missing-table", old_table, "team_memberships"),
            ("missing-column", old_col, "virtual_keys"),
        ):
            kw_old = {**kw, "keys_db": str(old_keys)}
            for op in (
                {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month", "max_requests": 10},
                {"op": "quota.remove", "scope_kind": "key", "scope_id": "k-full"},
            ):
                with self.subTest(db=label, op=op["op"]):
                    message = governance.validate_v12_ops([op], **kw_old)
                    self.assertTrue(message, "旧身份库未就绪时密钥配额 upsert/remove 应在预览拒绝")
                    self.assertIn("身份库缺少新身份模型表或列", message)
                    self.assertIn("admin migrate --keys", message)
                    self.assertIn("补齐", message)
                    if needle == "team_memberships":
                        self.assertIn("team_memberships", message)
            # 其他配额作用域照常
            self.assertIsNone(
                governance.validate_v12_ops(
                    [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 1000}],
                    **kw_old,
                ),
                f"{label}: 其他配额作用域不受密钥配额旧库检查影响",
            )
            self.assertIsNone(
                governance.validate_v12_ops(
                    [{"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "period": "month", "max_requests": 800}],
                    **kw_old,
                )
            )
            # 其他身份写操作照常
            self.assertIsNone(
                governance.validate_v12_ops(
                    [{"op": "key.set_allowed_models", "id": "k-full", "allowed_models": ["m-alpha"]}],
                    **kw_old,
                ),
                f"{label}: 其他身份写操作不受密钥配额旧库检查影响",
            )
            # 配读取照常
            self.assertTrue(governance.read_quotas(str(self.registry), str(self.admin), str(self.usage)))

        # 既有最小身份库夹具补齐后密钥配额校验通过
        self.assertIsNone(
            governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month", "max_requests": 10}],
                **kw,
            )
        )

    def test_ac2_list_quotas_and_api_quotas_same_source_and_fields_unchanged(self):
        policies = governance.read_quotas(str(self.registry), str(self.admin), str(self.usage))
        key_policies = {p["scope_id"]: p for p in policies if p["scope_kind"] == "key"}
        self.assertIn("k-full", key_policies)
        self.assertEqual(key_policies["k-full"]["max_amount_micros"], 5_000_000)
        result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(result["ok"], result)
        tool_rows = {row["scope_id"]: row for row in result["policies"] if row["scope_kind"] == "key"}
        self.assertEqual(set(tool_rows["k-full"]), QUOTA_LIST_KEYS)
        for field in ("max_requests", "max_tokens", "max_amount_micros", "rpm", "tpm", "concurrency", "period", "limit_mode", "overage_action"):
            self.assertEqual(tool_rows["k-full"][field], key_policies["k-full"][field], f"两线 {field} 同源一致")
        self.assertEqual(tool_rows["k-full"]["usage"], key_policies["k-full"]["usage"])
        self.assertEqual(tool_rows["k-full"]["used_percent"], key_policies["k-full"]["used_percent"])


class KeyQuotaRoutes145Tests(unittest.IsolatedAsyncioTestCase):
    """管理面路由：计划/应用/重载/幂等重放/权限/二次验证/旧库与不误清空。"""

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
        _write_sqlite(self.keys, KEYS_DDL + _keys_seed_sql())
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
        for login, role in (("orgadmin", "org_admin"), ("orgmember", "org_member")):
            account = self._create_account(login)
            self.accounts[login] = account
            self.roles[account] = role
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?, 'org-a', 'org_admin', 1)",
            (self.accounts["orgadmin"],),
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?, 'org-a', 'org_member', 1)",
            (self.accounts["orgmember"],),
        )
        conn.commit()
        conn.close()

        self.current_login = "root"
        self.ctx = self._ctx_for("root")
        self.admin_calls: list[dict] = []
        self.plan_override: tuple | None = None
        self.apply_override: tuple | None = None
        self.replay_apply = False
        self.impact = {"available": True, "model_groups": [], "organizations": []}

        async def fake_run_admin(doc, plan_only):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
            if self.plan_override is not None and plan_only:
                return self.plan_override
            if self.apply_override is not None and not plan_only:
                return self.apply_override
            changes = []
            for op in doc.get("ops") or []:
                if not isinstance(op, dict):
                    continue
                target = op.get("id") or (
                    str(op.get("scope_kind")) + "/" + str(op.get("scope_id"))
                    if op.get("scope_kind") else ""
                )
                changes.append({"op": str(op.get("op")), "id": str(target)})
            if not plan_only:
                self._apply_doc(doc)
            report = {
                "ok": True,
                "mode": "replay" if (not plan_only and self.replay_apply) else ("plan" if plan_only else "apply"),
                "change_id": doc.get("change_id") or "c_test_145",
                "replayed": bool(not plan_only and self.replay_apply),
                "changes": [] if (not plan_only and self.replay_apply) else changes,
                "reload_required": self._reload_required(doc),
                "errors": [],
                "notes": ["内容与上次一致，按幂等重放处理"] if (not plan_only and self.replay_apply) else [],
            }
            return (0, report, None, None)

        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
        self.record_reload = mock.AsyncMock()
        from server.auth.store import LoginRateLimiter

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
            mock.patch.object(main, "_used_tokens", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(60, 10, 300)),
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
        return {
            "account_id": self.accounts[login],
            "login_name": login,
            "display_name": login,
            "kind": "internal",
            "session_id": "sess-145-" + login,
        }

    def _as(self, login: str) -> None:
        self.current_login = login
        self.ctx = self._ctx_for(login)

    def _apply_doc(self, doc: dict) -> None:
        reg = sqlite3.connect(self.registry)
        try:
            for op in doc.get("ops") or []:
                if not isinstance(op, dict):
                    continue
                name = str(op.get("op") or "")
                if name == "quota.upsert":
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
                            op.get("reason") or "", doc.get("actor") or "root", "2026-12-01T00:00:00Z",
                        ),
                    )
                elif name == "quota.remove":
                    reg.execute(
                        "DELETE FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
                        (op.get("scope_kind"), op.get("scope_id")),
                    )
            reg.commit()
        finally:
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
            elif name.startswith("org.") or name.startswith("key."):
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

    def _key_row(self, key_id: str) -> dict | None:
        rows = _rows(self.keys, "SELECT * FROM virtual_keys WHERE id = ?", (key_id,))
        return rows[0] if rows else None

    def _all_keys(self) -> list[dict]:
        return _rows(self.keys, "SELECT * FROM virtual_keys ORDER BY id")

    async def _plan(self, op: dict, reason: str = "测试 145", form: dict | None = None):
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
        self.assertTrue(token, f"计划应签发 change_token: {body}")
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        applied = await self._apply(token, issued.json()["reauth_token"])
        return applied, body

    async def test_ac1_page_key_quota_set_modify_widen_clear_no_reload_and_cancel_zero_change(self):
        self._as("root")
        before_key = self._key_row("k-full")
        self.assertIsNotNone(before_key)
        before_quota = self._quota_row("key", "k-full")
        set_op = {
            "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "day",
            "max_requests": 80, "max_tokens": 80_000, "max_amount_micros": 4_000_000,
            "rpm": 8, "tpm": 80, "concurrency": 1, "limit_mode": "hard", "overage_action": "reject",
            "reason": "密钥日预算-145",
        }
        plan = await self._plan(set_op, reason="设置密钥预算")
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        self.assertFalse(body["report"]["reload_required"], "密钥配额计划应免重载")
        self.assertEqual(body["confirm"]["reload"], "不需要重载", "确认卡重载行显示不需要重载")
        self.assertTrue(body["reauth"]["required"], "配额修改是敏感操作")
        self.assertEqual(body["reauth"]["ops"], ["quota.upsert"])
        token = body["change_token"]
        self.assertTrue(token)
        self.assertEqual(len(self.admin_calls), 1)
        self.assertEqual(self._quota_row("key", "k-full"), before_quota, "计划阶段不落库")
        self.assertEqual(self._key_row("k-full"), before_key)

        # 取消：计划作废，零变化、不重载
        main._plans.pop(token, None)
        cancelled = await self._apply(token)
        self.assertEqual(cancelled.status_code, 422, cancelled.text)
        self.assertEqual(self._quota_row("key", "k-full"), before_quota, "取消预览零变化")
        self.assertEqual(self._key_row("k-full"), before_key)
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        # 缺二次验证与错密码：零变化、不重载、不调用应用
        plan2 = await self._plan(set_op, reason="设置密钥预算")
        token2 = plan2.json()["change_token"]
        missing = await self._apply(token2)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(self._quota_row("key", "k-full"), before_quota)
        wrong = await self._reauth(token2, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertEqual(self._quota_row("key", "k-full"), before_quota)
        self.assertEqual(len([c for c in self.admin_calls if not c["plan_only"]]), 0)

        # 正确二次验证：落库一次，不调用重载、不写重载审计，其他密钥字段不变
        issued = await self._reauth(token2, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        applied = await self._apply(token2, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertFalse(applied.json()["reload"]["called"], "密钥配额应用后不触发重载")
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0, "不写重载审计")
        row = self._quota_row("key", "k-full")
        self.assertEqual(
            (row["period"], row["max_requests"], row["max_tokens"], row["max_amount_micros"],
             row["rpm"], row["tpm"], row["concurrency"], row["limit_mode"], row["overage_action"], row["reason"]),
            ("day", 80, 80_000, 4_000_000, 8, 80, 1, "hard", "reject", "密钥日预算-145"),
        )
        self.assertEqual(self._key_row("k-full"), before_key, "设置配额不改 virtual_keys 其他字段")
        apply_calls = [c for c in self.admin_calls if not c["plan_only"]]
        self.assertEqual(len(apply_calls), 1)
        audit_raw = json.dumps(apply_calls, ensure_ascii=False)
        for forbidden in ("password", "reauth_token", "key_hash", "secret", PLAIN_SENTINEL):
            self.assertNotIn(forbidden, audit_raw)

        # 修改并放宽
        modify = {**set_op, "max_requests": 90, "max_tokens": 90_000, "max_amount_micros": 8_000_000, "reason": "放宽预算-145"}
        applied_mod, body_mod = await self._apply_quota_op(modify)
        self.assertEqual(applied_mod.status_code, 200, applied_mod.text)
        self.assertEqual(body_mod["confirm"]["reload"], "不需要重载")
        row_mod = self._quota_row("key", "k-full")
        self.assertEqual((row_mod["max_requests"], row_mod["max_amount_micros"], row_mod["reason"]), (90, 8_000_000, "放宽预算-145"))
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertEqual(self._key_row("k-full"), before_key)

        # 清空各限额字段（留空 = 继承，落库为 NULL），保留行
        cleared = {
            "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month",
            "limit_mode": "soft", "overage_action": "alert", "reason": "清空限额-145",
        }
        applied_clear, body_clear = await self._apply_quota_op(cleared)
        self.assertEqual(applied_clear.status_code, 200, applied_clear.text)
        self.assertEqual(body_clear["confirm"]["reload"], "不需要重载")
        row_clear = self._quota_row("key", "k-full")
        for field in ("max_requests", "max_tokens", "max_amount_micros", "rpm", "tpm", "concurrency"):
            self.assertIsNone(row_clear[field], f"清空 {field} 应落库为 NULL（继承）")
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertEqual(self._key_row("k-full"), before_key)

        # 移除策略：删除行，仍不重载
        remove = {"op": "quota.remove", "scope_kind": "key", "scope_id": "k-full"}
        applied_remove, body_remove = await self._apply_quota_op(remove)
        self.assertEqual(applied_remove.status_code, 200, applied_remove.text)
        self.assertEqual(body_remove["confirm"]["reload"], "不需要重载")
        self.assertIsNone(self._quota_row("key", "k-full"))
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertEqual(self._key_row("k-full"), before_key)

    async def test_ac1_key_quota_invalid_form_and_legacy_field_rejected_zero_change(self):
        self._as("root")
        before = self._quota_row("key", "k-full")
        spec = await self.client.get("/api/forms/quota_upsert")
        self.assertEqual(spec.status_code, 200, spec.text)
        fields = {field["name"]: field for field in spec.json()["fields"]}
        self.assertIn("max_amount", fields)
        self.assertNotIn("max_amount_micros", fields)
        self.assertIn("美元", fields["max_amount"]["label"])

        base_values = {"scope_kind": "key", "scope_id": "k-full", "period": "month"}
        valid = await self.client.post(
            "/api/forms/validate",
            json={"kind": "quota_upsert", "values": {**base_values, "max_amount": "0.00", "max_requests": "0"}},
        )
        self.assertEqual(valid.status_code, 200, valid.text)
        for amount in ("", "-1", "0", "0.000001", "12.5"):
            with self.subTest(valid_amount=amount):
                ok = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "quota_upsert", "values": {**base_values, "max_amount": amount}},
                )
                self.assertEqual(ok.status_code, 200, f"{amount}: {ok.text}")
        for bad in ("1.0000001", "-2", "abc", "1e3", "1,000", "12.", ".5", "+1", "9007199254.740992"):
            with self.subTest(bad_amount=bad):
                bad_resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "quota_upsert", "values": {**base_values, "max_amount": bad}},
                )
                self.assertEqual(bad_resp.status_code, 422, bad_resp.text)
                body = bad_resp.json()
                self.assertEqual(body.get("error"), "form_validation_failed")
                errors = body.get("errors", [])
                self.assertIn("max_amount", {item.get("field") for item in errors})
                message = " ".join(str(item.get("message") or "") for item in errors)
                self.assertIn("金额", message)
                self.assertRegex(message, r"美元|6 位小数")
        for bad_counts in ({"max_requests": "-2"}, {"max_requests": "1.5"}, {"max_tokens": "abc"}):
            with self.subTest(bad_counts=bad_counts):
                resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "quota_upsert", "values": {**base_values, **bad_counts}},
                )
                self.assertEqual(resp.status_code, 422, resp.text)

        for legacy in (
            {"max_amount_micros": "5000000"},
            {"max_amount_micros": "0"},
            {"max_amount_micros": "5000000", "max_amount": "5"},
            {"max_amount_micros": 0, "max_amount": "0"},
        ):
            with self.subTest(legacy=legacy):
                resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "quota_upsert", "values": {**base_values, **legacy}},
                )
                self.assertEqual(resp.status_code, 422, resp.text)
                body = resp.json()
                self.assertEqual(body.get("error"), "form_validation_failed")
                fields_with_error = {item.get("field") for item in body.get("errors", [])}
                self.assertIn("max_amount_micros", fields_with_error)
                message = " ".join(str(item.get("message") or "") for item in body.get("errors", []))
                self.assertIn("max_amount", message)
                self.assertIn("max_amount_micros", message)
        for empty_legacy in ({"max_amount_micros": ""}, {"max_amount_micros": None}):
            with self.subTest(empty_legacy=empty_legacy):
                resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "quota_upsert", "values": {**base_values, "max_amount": "5", **empty_legacy}},
                )
                self.assertEqual(resp.status_code, 200, resp.text)

        # /api/change/plan 的 form 声明与 /api/forms/validate 同规则；被拒不进网关、零落库
        for form_values in (
            {**base_values, "max_amount": "1.0000001"},
            {**base_values, "max_amount_micros": "5000000"},
        ):
            with self.subTest(plan_form=form_values):
                denied = await self._plan(
                    {"op": "quota.upsert"}, form={"kind": "quota_upsert", "values": form_values}
                )
                self.assertEqual(denied.status_code, 422, denied.text)
                self.assertEqual(denied.json().get("error"), "form_validation_failed")
        self.assertEqual(self.admin_calls, [], "表单校验被拒不得进入网关")
        self.assertEqual(main._plans, {})
        self.assertEqual(self._quota_row("key", "k-full"), before, "零落库、原配置不变")
        self.assertEqual(self.record_reload.await_count, 0)

    async def test_ac1_idempotent_replay_keeps_reload_flag_for_key_org_quota_identity_and_other_ops(self):
        self._as("root")
        # 1) 密钥配额与组织配额与身份库操作：计划/应用/重放均免重载、不写重载审计
        key_op = {
            "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month",
            "max_requests": 50, "limit_mode": "hard", "overage_action": "reject", "reason": "重放密钥预算",
        }
        applied, plan_body = await self._apply_quota_op(key_op)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(plan_body["confirm"]["reload"], "不需要重载")
        self.assertFalse(applied.json()["report"]["reload_required"])
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        self.replay_apply = True
        try:
            for op, sensitive in (
                (key_op, True),
                ({"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-b", "period": "month", "max_requests": 100}, True),
                ({"op": "key.set_allowed_models", "id": "k-full", "allowed_models": ["m-alpha"]}, False),
            ):
                with self.subTest(replay=op["op"], scope=op.get("scope_kind")):
                    self.gateway_reload.reset_mock()
                    self.record_reload.reset_mock()
                    plan = await self._plan(op)
                    self.assertEqual(plan.status_code, 200, plan.text)
                    body = plan.json()
                    token = body["change_token"]
                    proof = None
                    if sensitive:
                        issued = await self._reauth(token, PASSWORD)
                        self.assertEqual(issued.status_code, 200, issued.text)
                        proof = issued.json()["reauth_token"]
                    replay = await self._apply(token, proof)
                    self.assertEqual(replay.status_code, 200, replay.text)
                    report = replay.json()["report"]
                    self.assertTrue(report["replayed"])
                    self.assertFalse(report["reload_required"], "幂等重放保留计划算出的免重载结果")
                    self.assertFalse(replay.json()["reload"]["called"])
                    self.assertEqual(self.gateway_reload.await_count, 0)
                    self.assertEqual(self.record_reload.await_count, 0)

            # 2) 其他操作（团队配额）重放仍要求重载
            self.gateway_reload.reset_mock()
            self.record_reload.reset_mock()
            team_op = {"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "period": "month", "max_requests": 700}
            plan = await self._plan(team_op)
            body = plan.json()
            self.assertTrue(body["report"]["reload_required"])
            self.assertEqual(body["confirm"]["reload"], "需要，应用后会自动重载")
            token = body["change_token"]
            issued = await self._reauth(token, PASSWORD)
            replay = await self._apply(token, issued.json()["reauth_token"])
            self.assertEqual(replay.status_code, 200, replay.text)
            report = replay.json()["report"]
            self.assertTrue(report["replayed"])
            self.assertTrue(report["reload_required"], "非实时操作重放仍要求重载")
            self.assertTrue(replay.json()["reload"]["called"])
            self.assertEqual(self.gateway_reload.await_count, 1)
            self.assertEqual(self.record_reload.await_count, 1)
        finally:
            self.replay_apply = False

    async def test_ac1_quotas_endpoint_session_scope_filter_and_read_failure(self):
        # 未登录：401
        with mock.patch.object(main, "_session", return_value=None):
            unauth = await self.client.get("/api/quotas")
        self.assertEqual(unauth.status_code, 401)

        self._as("root")
        root_resp = await self.client.get("/api/quotas")
        self.assertEqual(root_resp.status_code, 200, root_resp.text)
        root_policies = root_resp.json()["policies"]
        root_keys = {(p["scope_kind"], p["scope_id"]) for p in root_policies}
        self.assertIn(("key", "k-full"), root_keys)
        self.assertIn(("key", "k-other-org"), root_keys)
        key_full_policy = next(p for p in root_policies if p["scope_kind"] == "key" and p["scope_id"] == "k-full")
        self.assertEqual(key_full_policy["max_amount_micros"], 5_000_000, "接口保留微单位字段不变")
        self.assertNotIn("max_amount", key_full_policy, "读取接口不新增美元字段")
        self.assertIn("usage", key_full_policy)
        self.assertIn("used_percent", key_full_policy)

        # 平台超管/成本管理员/运维/内部只读都按会话可读全量（不新增门控；与现行 /api/quotas 行为一致）
        for login in ("cost", "ops", "readonly"):
            self._as(login)
            with self.subTest(login=login):
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 200, resp.text)
                ids = {(p["scope_kind"], p["scope_id"]) for p in resp.json()["policies"]}
                self.assertEqual(ids, root_keys, f"{login} 应看到全量配额（无额外门控）")

        # 绑定范围角色只看绑定范围内策略（org-a 的密钥可见，org-b 的密钥不可见）
        for login in ("orgadmin", "orgmember"):
            self._as(login)
            with self.subTest(login=login):
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 200, resp.text)
                ids = {(p["scope_kind"], p["scope_id"]) for p in resp.json()["policies"]}
                self.assertIn(("key", "k-full"), ids)
                self.assertIn(("org", "org-a"), ids)
                self.assertNotIn(("key", "k-other-org"), ids, "绑定范围角色不得看到范围外密钥配额")
                self.assertNotIn(("org", "org-b"), ids)

        # 配额读取失败（登记库不存在）不报 500，返回空列表
        self._as("root")
        with mock.patch.object(main, "REGISTRY_DB", str(Path(self.tmp.name) / "missing-reg.db")):
            failed = await self.client.get("/api/quotas")
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual(failed.json()["policies"], [])

    async def test_ac2_chat_key_quota_plan_apply_same_operation_and_form_validation(self):
        self._as("root")
        page_op = {
            "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month",
            "max_requests": 50, "max_tokens": 50_000, "max_amount_micros": 5_000_000,
            "rpm": 5, "tpm": 50, "concurrency": 1, "limit_mode": "hard", "overage_action": "reject",
            "reason": "对话预算-145",
        }
        chat_form = {
            "kind": "quota_upsert",
            "values": {
                "scope_kind": "key", "scope_id": "k-full", "period": "month",
                "max_requests": "50", "max_tokens": "50000", "max_amount": "5",
                "rpm": "5", "tpm": "50", "concurrency": "1", "limit_mode": "hard",
                "overage_action": "reject", "reason": "对话预算-145",
            },
        }
        plan = await self._plan(page_op, form=chat_form)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertFalse(body["report"]["reload_required"])
        self.assertEqual(body["confirm"]["reload"], "不需要重载")
        sent = self.admin_calls[-1]["doc"]["ops"][0]
        self.assertEqual(sent, page_op, "对话表单与页面产出同一 quota.upsert 操作，op 仍用整数 max_amount_micros")
        token = body["change_token"]
        issued = await self._reauth(token, PASSWORD)
        applied = await self._apply(token, issued.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        row = self._quota_row("key", "k-full")
        self.assertEqual((row["max_requests"], row["max_amount_micros"], row["limit_mode"], row["reason"]),
                         (50, 5_000_000, "hard", "对话预算-145"))
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        # 对话旧字段 / 非法值在计划前被拒，零落库
        before = self._quota_row("key", "k-full")
        for bad_values in (
            {"scope_kind": "key", "scope_id": "k-full", "max_amount": "1.0000001"},
            {"scope_kind": "key", "scope_id": "k-full", "max_amount_micros": "5000000"},
            {"scope_kind": "key", "scope_id": "k-full", "max_amount_micros": 0, "max_amount": "0"},
        ):
            with self.subTest(bad_values=bad_values):
                denied = await self._plan(
                    {"op": "quota.upsert"},
                    form={"kind": "quota_upsert", "values": bad_values},
                )
                self.assertEqual(denied.status_code, 422, denied.text)
                self.assertEqual(denied.json().get("error"), "form_validation_failed")
        self.assertEqual(self._quota_row("key", "k-full"), before)
        self.assertEqual(self.record_reload.await_count, 0)

    async def test_ac3_key_quota_permissions_denied_roles_and_cross_scope_zero_change(self):
        before_quotas = _rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id")
        before_keys = self._all_keys()
        no_quota = ("ops", "readonly", "orgadmin", "orgmember")
        for login in no_quota:
            self._as(login)
            with self.subTest(login=login):
                for op in (
                    {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "max_requests": 10},
                    {"op": "quota.remove", "scope_kind": "key", "scope_id": "k-full"},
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
        self.assertEqual(main._plans, {})
        self.assertEqual(_rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"), before_quotas)
        self.assertEqual(self._all_keys(), before_keys)

        # 成本管理员：可写配额，但不能做密钥编辑
        self._as("cost")
        allowed = await self._plan(
            {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month", "max_requests": 50}
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        denied_key_edit = await self._plan(
            {"op": "key.set_allowed_models", "id": "k-full", "allowed_models": ["m-alpha"]}
        )
        self.assertEqual(denied_key_edit.status_code, 403, denied_key_edit.text)
        self.assertEqual(denied_key_edit.json().get("action"), "key.write")
        self.assertEqual((await self.client.get("/api/forms/quota_upsert")).status_code, 200)
        self.assertEqual((await self.client.get("/api/forms/key_set_allowed_models")).status_code, 403)

        # 绑定范围组织管理员：仅绑定组织内的密钥编辑可用，配额写不可见且直提 403；跨组织 403
        self._as("orgadmin")
        self.assertEqual((await self.client.get("/api/forms/quota_upsert")).status_code, 403)
        edit_form = await self.client.get("/api/forms/key_set_allowed_models")
        self.assertEqual(edit_form.status_code, 200, edit_form.text)
        bound_edit = await self._plan(
            {"op": "key.set_allowed_models", "id": "k-full", "allowed_models": ["m-alpha"]}
        )
        self.assertEqual(bound_edit.status_code, 200, bound_edit.text)
        cross_edit = await self._plan(
            {"op": "key.set_allowed_models", "id": "k-other-org", "allowed_models": ["m-alpha"]}
        )
        self.assertEqual(cross_edit.status_code, 403, cross_edit.text)
        self.assertEqual(cross_edit.json().get("error"), "forbidden")
        self.assertEqual(self._all_keys(), before_keys, "无权限/跨范围操作零变化")

    async def test_ac3_key_quota_reauth_missing_wrong_cross_plan_correct_once_and_cancel(self):
        self._as("root")
        before = self._quota_row("key", "k-full")
        op = {
            "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month",
            "max_requests": 70, "max_amount_micros": 3_000_000, "limit_mode": "hard",
            "overage_action": "reject", "reason": "密钥二次验证测试",
        }
        plan_a = await self._plan(op)
        plan_b = await self._plan({**op, "max_requests": 75}, reason="另一份计划")
        self.assertEqual(plan_a.status_code, 200, plan_a.text)
        self.assertEqual(plan_b.status_code, 200, plan_b.text)
        token_a = plan_a.json()["change_token"]
        token_b = plan_b.json()["change_token"]
        self.assertTrue(plan_a.json()["reauth"]["required"])
        self.assertEqual(self._quota_row("key", "k-full"), before)

        # 取消/未应用：零变化
        self.assertEqual(self._quota_row("key", "k-full"), before)
        # 缺凭证
        missing = await self._apply(token_a)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(self._quota_row("key", "k-full"), before)
        # 错误密码
        wrong = await self._reauth(token_a, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertNotIn(PASSWORD, wrong.text)
        self.assertNotIn(WRONG_PASSWORD, wrong.text)
        self.assertEqual(self._quota_row("key", "k-full"), before)
        # 伪造凭证
        forged = await self._apply(token_a, "forged-reauth-token-145")
        self.assertEqual(forged.status_code, 403, forged.text)
        self.assertEqual(forged.json()["error"], "reauth_invalid")
        self.assertEqual(self._quota_row("key", "k-full"), before)
        # 跨计划
        issued = await self._reauth(token_a, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        self.assertNotIn(PASSWORD, issued.text)
        cross = await self._apply(token_b, proof)
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json()["error"], "reauth_scope_mismatch")
        self.assertEqual(self._quota_row("key", "k-full"), before)
        self.assertEqual(len([c for c in self.admin_calls if not c["plan_only"]]), 0)

        # 正确二次验证：应用一次，免重载、无重载审计、审计无敏感信息
        applied = await self._apply(token_a, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(proof, applied.text)
        self.assertFalse(applied.json()["reload"]["called"])
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        row = self._quota_row("key", "k-full")
        self.assertEqual((row["max_requests"], row["max_amount_micros"], row["limit_mode"], row["overage_action"]),
                         (70, 3_000_000, "hard", "reject"))
        apply_calls = [c for c in self.admin_calls if not c["plan_only"]]
        self.assertEqual(len(apply_calls), 1, "正确二次验证后只落库一次")
        self.assertEqual(apply_calls[0]["doc"]["actor"], self.accounts["root"])
        audit_raw = json.dumps(apply_calls, ensure_ascii=False)
        for forbidden in ("password", "reauth_token", "key_hash", "secret", PLAIN_SENTINEL):
            self.assertNotIn(forbidden, audit_raw)
        # 同一计划重放不再次落库
        replay = await self._apply(token_a, proof)
        self.assertIn(replay.status_code, (403, 422), replay.text)
        self.assertEqual(len([c for c in self.admin_calls if not c["plan_only"]]), 1)
        # remove 也是敏感操作：缺凭证拒绝、正确后成功
        plan_rm = await self._plan({"op": "quota.remove", "scope_kind": "key", "scope_id": "k-full"})
        self.assertEqual(plan_rm.status_code, 200, plan_rm.text)
        self.assertEqual(plan_rm.json()["reauth"]["ops"], ["quota.remove"])
        rm_token = plan_rm.json()["change_token"]
        rm_missing = await self._apply(rm_token)
        self.assertEqual(rm_missing.status_code, 403, rm_missing.text)
        self.assertEqual(rm_missing.json()["error"], "reauth_required")
        rm_issued = await self._reauth(rm_token, PASSWORD)
        rm_applied = await self._apply(rm_token, rm_issued.json()["reauth_token"])
        self.assertEqual(rm_applied.status_code, 200, rm_applied.text)
        self.assertIsNone(self._quota_row("key", "k-full"))
        self.assertEqual(self.record_reload.await_count, 0)

    async def test_ac3_old_identity_db_and_old_registry_rejected_zero_change(self):
        self._as("root")
        before_quotas = _rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id")
        before_keys = self._all_keys()
        # 旧身份库缺表：密钥配额 upsert/remove 预览拒绝，提示迁移；其他作用域/操作照常
        old_keys = Path(self.tmp.name) / "old-keys.db"
        _write_sqlite(old_keys, KEYS_DDL + _keys_seed_sql())
        conn = sqlite3.connect(old_keys)
        conn.execute("DROP TABLE team_memberships")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(old_keys)):
            for op in (
                {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month", "max_requests": 10},
                {"op": "quota.remove", "scope_kind": "key", "scope_id": "k-full"},
            ):
                with self.subTest(old_identity=op["op"]):
                    denied = await self._plan(op)
                    self.assertEqual(denied.status_code, 422, denied.text)
                    body = denied.json()
                    self.assertEqual(body.get("error"), "change_document_rejected")
                    detail = body.get("detail") or ""
                    self.assertIn("身份库缺少新身份模型表或列", detail)
                    self.assertIn("admin migrate --keys", detail)
                    self.assertIsNone(body.get("change_token"))
            org_plan = await self._plan(
                {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 1000}
            )
            self.assertEqual(org_plan.status_code, 200, org_plan.text)
            key_edit_plan = await self._plan(
                {"op": "key.set_allowed_models", "id": "k-full", "allowed_models": ["m-alpha"]}
            )
            self.assertEqual(key_edit_plan.status_code, 200, key_edit_plan.text)
        self.assertEqual(_rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"), before_quotas)
        self.assertEqual(self._all_keys(), before_keys)
        self.assertEqual(self.record_reload.await_count, 0)

        # 旧登记库缺配额表：网关计划拒绝提示保留，不签发令牌、不进应用、零落库
        main._plans.clear()
        self.plan_override = (
            2,
            {
                "ok": False,
                "mode": "plan",
                "change_id": "c_test_145",
                "replayed": False,
                "changes": [],
                "errors": ["登记库缺少配额表（quota_policies），先运行 admin migrate --registry <path> 补齐"],
                "reload_required": False,
            },
            None,
            None,
        )
        try:
            rejected = await self._plan(
                {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month", "max_requests": 10}
            )
        finally:
            self.plan_override = None
        self.assertIn(rejected.status_code, (200, 422), rejected.text)
        body = rejected.json()
        self.assertFalse(body["report"]["ok"])
        self.assertIn("quota_policies", " ".join(body["report"].get("errors") or []))
        self.assertIn("admin migrate --registry", " ".join(body["report"].get("errors") or []))
        self.assertIsNone(body.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(_rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"), before_quotas)
        self.assertEqual(self._all_keys(), before_keys)

    async def test_ac4_key_quota_write_only_quota_policies_and_preserves_key_fields(self):
        self._as("root")
        before_key = self._key_row("k-full")
        before_all_keys = self._all_keys()
        steps = [
            {
                "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month",
                "max_requests": 60, "max_tokens": 60_000, "max_amount_micros": 3_000_000,
                "rpm": 6, "tpm": 60, "concurrency": 2, "limit_mode": "soft", "overage_action": "alert",
                "reason": "设置-145",
            },
            {
                "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month",
                "max_requests": 40, "max_tokens": 40_000, "max_amount_micros": 2_000_000,
                "rpm": 4, "tpm": 40, "concurrency": 1, "limit_mode": "hard", "overage_action": "reject",
                "reason": "修改-145",
            },
            {
                "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "day",
                "max_requests": 90, "max_tokens": 90_000, "max_amount_micros": 7_000_000,
                "rpm": 9, "tpm": 90, "concurrency": 2, "limit_mode": "soft", "overage_action": "alert",
                "reason": "放宽-145",
            },
            {
                "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-full", "period": "month",
                "max_requests": 80, "max_tokens": 80_000, "max_amount_micros": 6_000_000,
                "rpm": 8, "tpm": 80, "concurrency": 2, "limit_mode": "soft", "overage_action": "alert",
                "reason": "收紧-145",
            },
        ]
        for step in steps:
            with self.subTest(step=step["reason"]):
                applied, body = await self._apply_quota_op(step)
                self.assertEqual(applied.status_code, 200, applied.text)
                self.assertEqual(body["confirm"]["reload"], "不需要重载")
                self.assertEqual(self._key_row("k-full"), before_key, "设置/修改/放宽/收紧配额不改密钥任何其他字段")
                self.assertEqual(self._all_keys(), before_all_keys)
                self.assertEqual(self.record_reload.await_count, 0)
                sent_ops = self.admin_calls[-1]["doc"]["ops"]
                self.assertEqual([op["op"] for op in sent_ops], ["quota.upsert"])
                self.assertFalse(any(str(op["op"]).startswith("key.") for op in sent_ops), "不得生成 key.* 操作")
        applied_rm, body_rm = await self._apply_quota_op(
            {"op": "quota.remove", "scope_kind": "key", "scope_id": "k-full"}
        )
        self.assertEqual(applied_rm.status_code, 200, applied_rm.text)
        self.assertEqual(body_rm["confirm"]["reload"], "不需要重载")
        self.assertIsNone(self._quota_row("key", "k-full"))
        self.assertEqual(self._key_row("k-full"), before_key, "清空/移除配额不改密钥其他字段")
        self.assertEqual(self._all_keys(), before_all_keys)
        self.assertNotIn("key_alias", json.dumps(self.admin_calls, ensure_ascii=False))
        self.assertNotIn("allowed_models", json.dumps(self.admin_calls, ensure_ascii=False))
        self.assertNotIn(PLAIN_SENTINEL, json.dumps(self.admin_calls, ensure_ascii=False))
        self.assertNotIn(KEY_HASH_SENTINEL, json.dumps(self.admin_calls, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
