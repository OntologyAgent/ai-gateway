"""议题 #485 团队成员预算配置与实时生效：测试方案配套单测（先失败；只写测试不改实现）。

测试方案：docs/test/485-团队成员预算配置与实时生效.md
覆盖：
- AC-1：用户详情成员预算卡 / 团队详情成员列表 / 对话配额表单三入口读同一 /api/quotas 的
  team_member:<team>:<user> 策略；页面与对话同 quota.upsert / quota.remove 操作、美元换算整数微美元；
  团队详情成员行按 team_member 索引、未配置显示「未配置预算」、读取失败显示「配额读不了」不阻塞；
  应用成功后不调用重载、不写重载审计；取消/缺错二次验证零变化；不影响同一成员其他团队预算。
- AC-2：成员预算不超过团队与组织上限、修改上层回查下层成员预算、密钥回查团队成员层；
  团队/用户/团队成员关系不存在或停用（含 enabled=0）新增、修改、清空均在预览拒绝且零落库；
  对话与页面 team_member 的 scope_id 格式校验与提示一致；非法数值/旧字段拒绝零落库。
- AC-3：团队成员预算免重载口径（网关侧 Rust 测试源码）；管理面 plan/apply/重放对 team_member
  报 reload_required=false 且不重载，混合非实时作用域仍要求重载并触发重载。
- AC-4：无 quota.write 角色入口与直提 403 零变化；/api/quotas 与 list_quotas 的 team_member 读范围
  按所属团队绑定组织裁剪（裁决 8287297167，不按项目/所在团队二次收紧），跨组织、无绑定与无法证明
  归属隐藏；旧身份库未就绪时 /api/quotas 与 list_quotas 不返回 team_member 并在既有 note / A2UI 文本
  给迁移提示，用户/团队详情沿用 503 identity_model_not_ready，成员预算配置预览拒绝零写入，其他作用域照常。

夹具全部用临时 SQLite（TemporaryDirectory 自清）与明显测试哨兵，不读 `.local/` 或 `keys/`；
时间只用相对当前时刻生成；断言不硬编码易漂移的全局计数或全集。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.prefills import v12_prefills as v12
from server.chat.validation import validate_detailed
from server.core.v12_schema import V12_SCHEMA_SQL
from server.system import catalog_governance as governance

PASSWORD = "StrongPassw0rd!-485"
WRONG_PASSWORD = "StrongPassw0rd!-485-wrong"
PLAIN_SENTINEL = "agw-485-plaintext-sentinel-do-not-leak"
KEY_HASH_SENTINEL = "hash-sentinel-485"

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
INSERT INTO model_groups VALUES ('m-alpha', 'Alpha', '', 1, NULL, NULL, 'priority', 1);
"""

SEED_QUOTA_SQL = """
INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) VALUES
('org', 'org-a', 'month', 50000000, 1000000, 1000, 100, 1000, 10, 'soft', 'alert', '组织上限-485', 'root', '2026-12-01T00:00:00Z'),
('org', 'org-b', 'month', 9000000, 200000, 500, 50, 500, 5, 'soft', 'alert', '对照组织-485', 'root', '2026-12-01T00:00:00Z'),
('team', 'tm-a', 'month', 40000000, 800000, 500, 80, 800, 8, 'soft', 'alert', '团队上限-485', 'root', '2026-12-01T00:00:00Z'),
('team', 'tm-a2', 'month', 40000000, 800000, 400, 80, 800, 8, 'soft', 'alert', '同组织其他团队-485', 'root', '2026-12-01T00:00:00Z'),
('team', 'tm-b', 'month', 40000000, 800000, 300, 80, 800, 8, 'soft', 'alert', '对照团队-485', 'root', '2026-12-01T00:00:00Z'),
('project', 'p-a', 'month', 30000000, 600000, 300, 60, 600, 6, 'soft', 'alert', '项目上限-485', 'root', '2026-12-01T00:00:00Z'),
('user', 'u1', 'month', 20000000, 500000, 400, 50, 500, 5, 'soft', 'alert', '用户上限-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-a:u1', 'month', 20000000, 500000, 200, 50, 500, 5, 'soft', 'alert', '成员预算-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-a:u2', 'month', 10000000, 200000, 100, 20, 200, 2, 'soft', 'alert', '同团队其他成员-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-a2:u1', 'month', 15000000, 300000, 150, 30, 300, 3, 'soft', 'alert', '同成员其他团队-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-a:u-dm', 'month', 5000000, 100000, 50, 10, 100, 1, 'soft', 'alert', '成员关系已停用的孤儿预算-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-a:u-nomem', 'month', 5000000, 100000, 50, 10, 100, 1, 'soft', 'alert', '无成员关系的孤儿预算-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-b:u1', 'month', 12000000, 200000, 120, 20, 200, 2, 'soft', 'alert', '其他组织成员预算-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-indep:u1', 'month', 8000000, 100000, 80, 10, 100, 1, 'soft', 'alert', '独立团队成员预算-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-off:u1', 'month', 6000000, 100000, 60, 10, 100, 1, 'soft', 'alert', '停用团队成员预算-485', 'root', '2026-12-01T00:00:00Z'),
('team_member', 'tm-missing:u1', 'month', 4000000, 100000, 40, 10, 100, 1, 'soft', 'alert', '缺失团队成员预算-485', 'root', '2026-12-01T00:00:00Z'),
('key', 'k-tm', 'month', 10000000, 100000, 150, 10, 100, 2, 'soft', 'alert', '密钥层级对照-485', 'root', '2026-12-01T00:00:00Z');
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
    VALUES ('org-a', 't1', 'internal', 1, '研发部', 'CC-1001', '张三（测试联系人）', 'owner-485@example.com', '["m-alpha"]');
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
INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
    VALUES ('u-dm', 't1', 'internal', 'dave', 'Dave', 1, 'active');
INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
    VALUES ('u-nomem', 't1', 'internal', 'erin', 'Erin', 1, 'active');
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
    VALUES ('u1', 'org-a', 'org_admin', 1);
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
    VALUES ('u2', 'org-a', 'org_member', 1);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-a', 't1', 'org-a', '团队 A', NULL, NULL, 1, NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-a2', 't1', 'org-a', '团队 A2', NULL, NULL, 1, NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-b', 't1', 'org-b', '团队 B', NULL, NULL, 1, NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-off', 't1', 'org-a', '停用团队', NULL, NULL, 0, NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-indep', 't1', NULL, '独立团队', NULL, NULL, 1, NULL);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', 'u1', 'admin', 1);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', 'u2', 'user', 1);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', 'u-off', 'user', 1);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a', 'u-dm', 'user', 0);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a2', 'u1', 'user', 1);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-b', 'u1', 'admin', 1);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-off', 'u1', 'admin', 1);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-indep', 'u1', 'admin', 1);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-a', 't1', 'tm-a', NULL, '项目 A', NULL, 1, NULL);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-a2', 't1', 'tm-a2', NULL, '项目 A2', NULL, 1, NULL);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-b', 't1', 'tm-b', NULL, '项目 B', NULL, 1, NULL);
INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('agent-a', 't1', 'Agent A', 1, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, blocked,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-tm', 't1', 'hash-sentinel-485-tm', 1, 'agw-485a', 0,
    'u1', 'org-a', 'tm-a', 'p-a', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, blocked,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-other-team', 't1', 'hash-sentinel-485-ot', 1, 'agw-485b', 0,
    'u1', 'org-a', 'tm-a2', 'p-a2', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, blocked,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-other-member', 't1', 'hash-sentinel-485-om', 1, 'agw-485c', 0,
    'u2', 'org-a', 'tm-a', 'p-a', NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, blocked,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-personal', 't1', 'hash-sentinel-485-p', 1, 'agw-485d', 0,
    'u1', 'org-a', NULL, NULL, NULL, 0);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, blocked,
    user_id, organization_id, team_id, project_id, agent_id, is_service_account)
VALUES ('k-team', 't1', 'hash-sentinel-485-t', 1, 'agw-485e', 0,
    NULL, 'org-a', 'tm-a', NULL, NULL, 1);
"""

USAGE_DDL = """
CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
CREATE TABLE usage_daily (
    day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
    virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER,
    calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER,
    cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT,
    user_id TEXT, team_id TEXT, agent_id TEXT
);
"""

TEAM_MEMBER_REALTIME = "team_member"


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


def _utc_today() -> str:
    """调用时刻的当前 UTC 日期（只在运行期生成，避免模块加载固化日期）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class _BaseData485:
    """临时库与查询夹具；纯校验测试与路由测试共用。"""

    def _prepare_databases(self) -> None:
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
        _write_sqlite(self.usage, USAGE_DDL)
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
        ]
        for patcher in self.patches:
            patcher.start()

    def _stop_databases(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _kw(self, *, keys: Path | None = None) -> dict:
        return dict(
            registry_db=str(self.registry),
            keys_db=str(keys or self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )

    def _quota_row(self, scope_kind: str, scope_id: str) -> dict | None:
        rows = _rows(
            self.registry,
            "SELECT * FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope_kind, scope_id),
        )
        return rows[0] if rows else None

    def _all_quota_rows(self) -> list[dict]:
        return _rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id, period")

    def _reset_quotas(self, sql: str) -> None:
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute("DELETE FROM quota_policies")
            if sql.strip():
                conn.executescript(sql)
            conn.commit()
        finally:
            conn.close()

    def _old_keys_db(self, name: str, *, drop: tuple[str, ...] = (), missing_enabled: bool = False) -> Path:
        """旧版身份数据：缺表、缺列或 team_memberships 缺 enabled 列。"""
        path = Path(self.tmp.name) / name
        _write_sqlite(path, KEYS_DDL)
        conn = sqlite3.connect(path)
        try:
            for table in drop:
                conn.execute(f"DROP TABLE {table}")
            if missing_enabled:
                conn.execute("ALTER TABLE team_memberships RENAME TO team_memberships_old")
                conn.execute("CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, PRIMARY KEY (team_id, user_id))")
                conn.execute("INSERT INTO team_memberships (team_id, user_id, role) SELECT team_id, user_id, role FROM team_memberships_old")
                conn.execute("DROP TABLE team_memberships_old")
            conn.commit()
        finally:
            conn.close()
        return path

    def _old_copy_of_current_keys(self, name: str, *, drop: tuple[str, ...] = ()) -> Path:
        """基于当前身份库（含测试账号的绑定关系）复制一份旧库并删表/删列。"""
        import shutil

        path = Path(self.tmp.name) / name
        shutil.copyfile(self.keys, path)
        conn = sqlite3.connect(path)
        try:
            for table in drop:
                conn.execute(f"DROP TABLE {table}")
            conn.commit()
        finally:
            conn.close()
        return path


class TeamMemberBudgetValidation485Tests(_BaseData485, unittest.TestCase):
    """校验层、对话表单/预填/A2UI 与读范围裁剪（不起路由）。"""

    def setUp(self) -> None:
        self._prepare_databases()

    def tearDown(self) -> None:
        self._stop_databases()

    def test_ac1_team_member_chat_form_prefill_scope_id_hint_and_copy(self):
        upsert = chat_write.WRITE_KINDS["quota_upsert"]
        remove = chat_write.WRITE_KINDS["quota_remove"]
        fields = {field["name"]: field for field in upsert["fields"]}
        self.assertIn("team_member", upsert["properties"]["scope_kind"]["enum"])
        scope_hint = " ".join(
            str(fields["scope_id"].get(key) or "")
            for key in ("label", "placeholder", "help", "description")
        ) + " " + str(upsert.get("description") or "")
        self.assertRegex(
            scope_hint,
            r"团队编号[:：]用户编号|team_id:user_id",
            "对话配额表单需提示 team_member 的 scope_id 格式为「团队编号:用户编号」",
        )

        for name, meta in (("quota_upsert", upsert), ("quota_remove", remove)):
            combined = str(meta.get("description") or "") + " " + str(meta.get("summary") or "")
            self.assertRegex(
                combined,
                r"(组织|密钥|团队成员)[^；。]{0,24}(组织|密钥|团队成员)[^；。]{0,24}(组织|密钥|团队成员)",
                f"{name} 说明一次列全组织层、密钥层与团队成员预算三个实时作用域",
            )
            self.assertIn("组织", combined)
            self.assertIn("密钥", combined)
            self.assertIn("团队成员", combined)
            self.assertRegex(combined, r"不需要重载|免重载|立即生效", f"{name} 写清实时作用域不需要重载")
            self.assertIn("自动重载", combined, f"{name} 写清其他作用域仍自动重载")
            self.assertNotIn("团队、团队成员、项目、用户、Agent", combined, f"{name} 不得再写团队成员仍自动重载")
            self.assertRegex(
                combined,
                r"团队、项目、用户、Agent[^；。]{0,16}自动重载|自动重载[^；。]{0,16}团队、项目、用户、Agent",
                f"{name} 仍列出非实时作用域为团队、项目、用户、Agent",
            )

        # 预填现有团队成员工预算全部字段，金额按美元文本回填；不含旧字段。
        values, err = v12.prefill_quota_upsert({"scope_kind": "team_member", "scope_id": "tm-a:u1"})
        self.assertIsNone(err)
        self.assertIsNotNone(values)
        values = values or {}
        self.assertEqual(values["scope_kind"], "team_member")
        self.assertEqual(values["scope_id"], "tm-a:u1")
        self.assertEqual(values["max_amount"], "20")
        self.assertEqual(values["max_requests"], "200")
        self.assertEqual(values["max_tokens"], "500000")
        self.assertEqual(values["rpm"], "50")
        self.assertEqual(values["tpm"], "500")
        self.assertEqual(values["concurrency"], "5")
        self.assertEqual(values["limit_mode"], "soft")
        self.assertEqual(values["overage_action"], "alert")
        self.assertEqual(values["reason"], "成员预算-485")
        self.assertNotIn("max_amount_micros", values)

        proposed = chat_write.propose("quota_upsert", {"scope_kind": "team_member", "scope_id": "tm-a:u1"})
        self.assertTrue(proposed.get("ok"), proposed)
        form_fields = {field["name"]: field for field in proposed["form"]["fields"]}
        self.assertEqual(form_fields["scope_id"]["value"], "tm-a:u1")
        self.assertEqual(form_fields["max_amount"]["value"], "20")

        # 表单与预览同一格式校验：合法通过；非法格式由 scope_id 字段可读拒绝。
        base = {"scope_kind": "team_member", "scope_id": "tm-a:u1"}
        self.assertEqual(chat_write.validate_values("quota_upsert", base), [])
        self.assertEqual(chat_write.validate_values("quota_remove", base), [])
        for bad in ("tm-a", ":u1", "tm-a:", "a:b:c", "tm-a:u 1", "TM-A:u1"):
            for kind in ("quota_upsert", "quota_remove"):
                with self.subTest(bad=bad, kind=kind):
                    detailed = validate_detailed(kind, {**base, "scope_id": bad}, chat_write.WRITE_KINDS)
                    scope_errors = [item for item in detailed if item.get("field") == "scope_id"]
                    self.assertTrue(scope_errors, f"{kind} 应拒绝非法 team_member scope_id：{bad}")
                    message = " ".join(str(item.get("message") or "") for item in scope_errors)
                    self.assertIn("团队成员", message)
                    self.assertRegex(message, r"团队编号[:：]用户编号|team_id:user_id")

    def test_ac2_team_member_hierarchy_each_parent_layer_and_raise_parent_check(self):
        kw = self._kw()
        member_op = {
            "op": "quota.upsert",
            "scope_kind": "team_member",
            "scope_id": "tm-a:u1",
            "period": "month",
            "max_requests": 400,
            "max_amount_micros": 15_000_000,
        }
        # 1) 超过组织上限（团队上限放宽）：点名团队成员工与组织层双方数值。
        self._reset_quotas(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, max_amount_micros) VALUES "
            "('org', 'org-a', 'month', 300, 10000000), ('team', 'tm-a', 'month', 900, 30000000)"
        )
        before = self._all_quota_rows()
        message = governance.validate_v12_ops([member_op], **kw)
        self.assertTrue(message, "成员预算超过组织上限应被拒绝")
        self.assertIn("团队成员", message)
        self.assertIn("tm-a:u1", message)
        self.assertIn("组织", message)
        self.assertIn("org-a", message)
        self.assertIn("400", message)
        self.assertIn("300", message)
        self.assertIn("请求上限", message)
        self.assertNotIn("max_requests", message)
        self.assertEqual(self._all_quota_rows(), before, "层级拒绝零落库")

        # 2) 超过团队上限：点名团队层双方数值。
        self._reset_quotas(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, max_amount_micros) VALUES "
            "('org', 'org-a', 'month', 900, 50000000), ('team', 'tm-a', 'month', 350, 40000000)"
        )
        before = self._all_quota_rows()
        message = governance.validate_v12_ops([member_op], **kw)
        self.assertTrue(message, "成员预算超过团队上限应被拒绝")
        self.assertIn("团队成员", message)
        self.assertIn("tm-a:u1", message)
        self.assertIn("团队", message)
        self.assertIn("tm-a", message)
        self.assertIn("400", message)
        self.assertIn("350", message)
        self.assertEqual(self._all_quota_rows(), before)

        # 3) 金额上限同样按层级拒绝并用中文字段名。
        amount_op = {
            "op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1",
            "period": "month", "max_amount_micros": 60_000_000,
        }
        self._reset_quotas(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros) VALUES "
            "('org', 'org-a', 'month', 50000000), ('team', 'tm-a', 'month', 40000000)"
        )
        message = governance.validate_v12_ops([amount_op], **kw)
        self.assertTrue(message)
        self.assertIn("金额上限", message)
        self.assertNotIn("max_amount_micros", message)
        self.assertIn("40000000", message)
        self.assertIn("60000000", message)

        # 4) 降低团队上限时回查已有成员预算。
        self._reset_quotas(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests) VALUES "
            "('org', 'org-a', 'month', 900), ('team', 'tm-a', 'month', 500), "
            "('team_member', 'tm-a:u1', 'month', 200), ('team_member', 'tm-a:u2', 'month', 100)"
        )
        before = self._all_quota_rows()
        lowered = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "period": "month", "max_requests": 150}],
            **kw,
        )
        self.assertTrue(lowered, "降低团队上限低于已有成员预算应拒绝")
        self.assertIn("团队成员", lowered)
        self.assertIn("tm-a:u1", lowered)
        self.assertIn("200", lowered)
        self.assertIn("150", lowered)
        self.assertEqual(self._all_quota_rows(), before)

        # 5) 降低组织上限时回查已有成员预算（含同组织其他团队）。
        self._reset_quotas(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests) VALUES "
            "('org', 'org-a', 'month', 900), ('team', 'tm-a', 'month', 25), ('team', 'tm-a2', 'month', 25), "
            "('team_member', 'tm-a:u1', 'month', 40), ('team_member', 'tm-a:u2', 'month', 20)"
        )
        before = self._all_quota_rows()
        lowered_org = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 30}],
            **kw,
        )
        self.assertTrue(lowered_org, "降低组织上限低于已有成员预算应拒绝")
        self.assertIn("团队成员", lowered_org)
        self.assertIn("tm-a:u1", lowered_org)
        self.assertIn("40", lowered_org)
        self.assertIn("30", lowered_org)
        self.assertEqual(self._all_quota_rows(), before)

        # 6) 密钥预算回查团队成员层。
        self._reset_quotas(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests) VALUES "
            "('team_member', 'tm-a:u1', 'month', 100)"
        )
        before = self._all_quota_rows()
        key_over = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-tm", "period": "month", "max_requests": 150}],
            **kw,
        )
        self.assertTrue(key_over, "密钥预算超过团队成员层应拒绝")
        self.assertIn("团队成员", key_over)
        self.assertIn("tm-a:u1", key_over)
        self.assertIn("100", key_over)
        self.assertIn("150", key_over)
        self.assertEqual(self._all_quota_rows(), before)

        # 6b) 降低团队成员层上限时回查挂在它下面的密钥预算。
        self._reset_quotas(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests) VALUES "
            "('team_member', 'tm-a:u1', 'month', 200), ('key', 'k-tm', 'month', 150)"
        )
        before = self._all_quota_rows()
        member_lowered = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_requests": 100}],
            **kw,
        )
        self.assertTrue(member_lowered, "降低团队成员上限低于已有密钥预算应拒绝")
        self.assertIn("k-tm", member_lowered)
        self.assertIn("团队成员", member_lowered)
        self.assertIn("150", member_lowered)
        self.assertIn("100", member_lowered)
        self.assertEqual(self._all_quota_rows(), before)

        # 7) 合法范围内配置通过（成员 ≤ 团队 ≤ 组织）。
        self._reset_quotas(SEED_QUOTA_SQL)
        legal = {
            "op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1",
            "period": "month", "max_requests": 300, "max_tokens": 600000, "max_amount_micros": 15_000_000,
            "rpm": 70, "tpm": 700, "concurrency": 7, "limit_mode": "hard", "overage_action": "reject",
            "reason": "合法成员预算-485",
        }
        self.assertIsNone(governance.validate_v12_ops([legal], **kw), "合法范围内成员预算应通过预览校验")

    def test_ac2_team_member_object_membership_and_old_identity_validation(self):
        kw = self._kw()
        before = self._all_quota_rows()
        object_cases = [
            ("upsert", "tm-missing:u1", "团队不存在", "tm-missing"),
            ("remove", "tm-missing:u1", "团队不存在", "tm-missing"),
            ("upsert", "tm-off:u1", "团队已停用", "tm-off"),
            ("remove", "tm-off:u1", "团队已停用", "tm-off"),
            ("upsert", "tm-a:u-missing", "用户不存在", "u-missing"),
            ("remove", "tm-a:u-missing", "用户不存在", "u-missing"),
            ("upsert", "tm-a:u-off", "用户已停用", "u-off"),
            ("remove", "tm-a:u-off", "用户已停用", "u-off"),
            ("upsert", "tm-a:u-nomem", "团队成员关系不存在", "tm-a:u-nomem"),
            ("remove", "tm-a:u-nomem", "团队成员关系不存在", "tm-a:u-nomem"),
            ("upsert", "tm-a:u-dm", "团队成员关系已停用", "tm-a:u-dm"),
            ("remove", "tm-a:u-dm", "团队成员关系已停用", "tm-a:u-dm"),
        ]
        for action, scope_id, expected, needle in object_cases:
            with self.subTest(action=action, scope_id=scope_id):
                if action == "upsert":
                    op = {
                        "op": "quota.upsert", "scope_kind": "team_member", "scope_id": scope_id,
                        "period": "month", "max_requests": 10,
                    }
                else:
                    op = {"op": "quota.remove", "scope_kind": "team_member", "scope_id": scope_id}
                message = governance.validate_v12_ops([op], **kw)
                self.assertTrue(message, f"{action} {scope_id} 应被拒绝")
                self.assertIn(expected, message)
                self.assertIn(needle, message)
                self.assertEqual(self._all_quota_rows(), before, "对象/关系拒绝零落库")
        # 停用对象上的孤儿成员预算不由 quota.remove 清理。
        self.assertIsNotNone(self._quota_row("team_member", "tm-a:u-dm"), "停用成员关系上的孤儿预算保持原样")

        # 非法 scope_id 文案修正错字并给格式提示。
        malformed = governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a", "period": "month"}], **kw
        )
        self.assertTrue(malformed)
        self.assertNotIn("团队成 scope_id", malformed, "不得保留错字「团队成」")
        self.assertIn("团队成员", malformed)
        self.assertRegex(malformed, r"团队编号[:：]用户编号|team_id:user_id")

        # 旧身份库缺表/缺列：成员预算新增/修改/清空均拒绝并提示迁移，其他作用域照常。
        for label, old_path in (
            ("missing-users", self._old_keys_db("old-485-missing-users.db", drop=("users",))),
            ("missing-team-memberships", self._old_keys_db("old-485-missing-memberships.db", drop=("team_memberships",))),
            ("missing-enabled-column", self._old_keys_db("old-485-missing-enabled.db", missing_enabled=True)),
        ):
            with self.subTest(old_identity=label):
                old_kw = self._kw(keys=old_path)
                for op in (
                    {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_requests": 10},
                    {"op": "quota.remove", "scope_kind": "team_member", "scope_id": "tm-a:u1"},
                ):
                    message = governance.validate_v12_ops([op], **old_kw)
                    self.assertTrue(message, f"{label} {op['op']} 应拒绝")
                    self.assertIn("身份库缺少新身份模型表或列", message)
                    self.assertIn("admin migrate --keys", message)
                    self.assertNotIn("用户不存在", message, "旧库缺用户表不得跳过用户校验或误报不存在")
                self.assertIsNone(
                    governance.validate_v12_ops(
                        [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 1000}],
                        **old_kw,
                    ),
                    f"{label} 其他配额作用域仍照常",
                )
        self.assertEqual(self._all_quota_rows(), before, "旧库拒绝零落库")

    def test_ac4_filter_quotas_scope_team_member_ruling_a_and_old_identity_fail_closed(self):
        policies = [
            {"scope_kind": "org", "scope_id": "org-a"},
            {"scope_kind": "org", "scope_id": "org-b"},
            {"scope_kind": "team", "scope_id": "tm-a"},
            {"scope_kind": "team", "scope_id": "tm-a2"},
            {"scope_kind": "team", "scope_id": "tm-b"},
            {"scope_kind": "project", "scope_id": "p-a"},
            {"scope_kind": "project", "scope_id": "p-b"},
            {"scope_kind": "user", "scope_id": "u1"},
            {"scope_kind": "key", "scope_id": "k-tm"},
            {"scope_kind": "team_member", "scope_id": "tm-a:u1"},
            {"scope_kind": "team_member", "scope_id": "tm-a2:u1"},
            {"scope_kind": "team_member", "scope_id": "tm-b:u1"},
            {"scope_kind": "team_member", "scope_id": "tm-indep:u1"},
            {"scope_kind": "team_member", "scope_id": "tm-missing:u1"},
        ]
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES "
                "('acc-orgadmin-a', 'org-a', 'org_admin', 1),"
                "('acc-orgmember-a', 'org-a', 'org_member', 1),"
                "('acc-intmember-a', 'org-a', 'org_member', 1),"
                "('acc-orgadmin-b', 'org-b', 'org_admin', 1)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES "
                "('tm-a', 'acc-orgmember-a', 'user', 1)"
            )
            conn.commit()
        finally:
            conn.close()

        def visible(account: str, role: str) -> list[tuple[str, str]]:
            ctx = {"account_id": account, "kind": "external"}
            with mock.patch.object(main, "_role_of", return_value=role):
                kept = governance.filter_quotas_for_scope(main, ctx, policies)
            return [(item["scope_kind"], item["scope_id"]) for item in kept]

        root_all = visible("acc-root", "platform_admin")
        self.assertIn(("team_member", "tm-a:u1"), root_all)
        self.assertIn(("team_member", "tm-b:u1"), root_all)

        admin_a = visible("acc-orgadmin-a", "org_admin")
        self.assertIn(("team_member", "tm-a:u1"), admin_a)
        self.assertIn(("team_member", "tm-a2:u1"), admin_a, "绑定组织内其他团队成员预算可见（不按所在/管理团队二次收紧）")
        self.assertNotIn(("team_member", "tm-b:u1"), admin_a, "跨组织成员预算隐藏")
        self.assertNotIn(("team_member", "tm-indep:u1"), admin_a, "无绑定组织（独立团队）成员预算隐藏")
        self.assertNotIn(("team_member", "tm-missing:u1"), admin_a, "无法证明归属的成员预算隐藏")
        self.assertNotIn(("org", "org-b"), admin_a)

        member_a = visible("acc-orgmember-a", "org_member")
        self.assertIn(("team_member", "tm-a:u1"), member_a)
        self.assertIn(("team_member", "tm-a2:u1"), member_a, "裁决 8287297167：不按项目范围二次收紧成员预算可见性")
        self.assertNotIn(("team_member", "tm-b:u1"), member_a)

        intmember_a = visible("acc-intmember-a", "internal_member")
        self.assertIn(("team_member", "tm-a:u1"), intmember_a)
        self.assertIn(("team_member", "tm-a2:u1"), intmember_a)
        self.assertNotIn(("team_member", "tm-b:u1"), intmember_a)

        admin_b = visible("acc-orgadmin-b", "org_admin")
        self.assertIn(("team_member", "tm-b:u1"), admin_b)
        self.assertNotIn(("team_member", "tm-a:u1"), admin_b)
        self.assertNotIn(("org", "org-a"), admin_b)

        self.assertEqual(visible("acc-nobind", "org_admin"), [], "无绑定失败关闭，不返回任何策略")
        self.assertEqual(visible("acc-nobind-2", "org_member"), [], "绑定失效失败关闭")

        # 旧身份库未就绪：team_member 失败关闭隐藏；其他作用域照常；根账号也不例外。
        old_path = self._old_copy_of_current_keys("old-485-filter.db", drop=("team_memberships",))
        with mock.patch.object(main, "KEYS_DB", str(old_path)):
            root_old = visible("acc-root", "platform_admin")
            admin_old = visible("acc-orgadmin-a", "org_admin")
        for got, label in ((root_old, "root"), (admin_old, "orgadmin")):
            self.assertFalse([item for item in got if item[0] == "team_member"], f"{label} 旧库不得返回成员预算")
        self.assertIn(("org", "org-a"), root_old, "旧库其他配额作用域照常")
        self.assertIn(("org", "org-a"), admin_old)
        self.assertNotIn(("org", "org-b"), admin_old)

    def test_ac4_old_identity_db_quotas_and_list_quotas_note_and_a2ui_hint(self):
        # 正常库：/api/quotas 与 list_quotas 同源返回团队成员预算，note 不含迁移提示，A2UI 无迁移文本块。
        result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(result.get("ok"), result)
        scopes = {(row["scope_kind"], row["scope_id"]) for row in result["policies"]}
        self.assertIn(("team_member", "tm-a:u1"), scopes)
        self.assertNotIn("admin migrate --keys", str(result.get("note") or ""))
        blocks, diag = chat_a2ui.blocks_for_tool("list_quotas", result, "p485")
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["title"], "配额策略")
        rows_text = json.dumps(blocks[0]["rows"], ensure_ascii=False)
        self.assertIn("tm-a:u1", rows_text)
        self.assertFalse(
            any(block.get("component") == "Text" and "admin migrate --keys" in str(block.get("text") or "") for block in blocks),
            "正常库 A2UI 不应出现迁移提示",
        )

        old_path = self._old_keys_db("old-485-tools.db", drop=("team_memberships",))
        with mock.patch.object(main, "KEYS_DB", str(old_path)):
            old_result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(old_result.get("ok"), old_result)
        old_scopes = {(row["scope_kind"], row["scope_id"]) for row in old_result["policies"]}
        self.assertNotIn(("team_member", "tm-a:u1"), old_scopes, "旧库 list_quotas 不返回团队成员预算")
        self.assertIn(("org", "org-a"), old_scopes, "旧库其他作用域照常返回")
        for row in old_result["policies"]:
            for required in (
                "scope_kind", "scope_id", "period", "max_requests", "max_tokens",
                "max_amount_micros", "rpm", "tpm", "concurrency", "limit_mode",
                "overage_action", "used_percent", "remaining", "over_by", "usage",
            ):
                self.assertIn(required, row, f"list_quotas 返回字段不变（缺 {required}）")
            self.assertNotIn("migrate", " ".join(row.keys()))
        note = str(old_result.get("note") or "")
        self.assertIn("配额计数为进程内近似值", note, "既有 note 保留")
        self.assertIn("admin migrate --keys", note, "迁移提示写入既有 note")
        old_blocks, old_diag = chat_a2ui.blocks_for_tool("list_quotas", old_result, "p485")
        self.assertEqual(old_diag, [])
        old_rows_text = json.dumps(old_blocks[0]["rows"], ensure_ascii=False)
        self.assertNotIn("tm-a:u1", old_rows_text, "旧库 A2UI 配额表不展示团队成员预算")
        self.assertTrue(
            any(
                block.get("component") == "Text" and "admin migrate --keys" in str(block.get("text") or "")
                for block in old_blocks
            ),
            "旧库迁移提示需由 A2UI list_quotas 渲染为文本块",
        )
        self.assertNotIn(PLAIN_SENTINEL, json.dumps(old_blocks, ensure_ascii=False))
        self.assertNotIn(KEY_HASH_SENTINEL, json.dumps(old_blocks, ensure_ascii=False))


    def test_ac4_list_quotas_a2ui_and_chat_prefill_attribution_display_raw_for_internal(self):
        # D-3 同根因（COO 2027-01-02 新规 + 设计补充）：可见行内归属/来源字段展示口径。
        # 对话 list_quotas 与 A2UI 仅内部不受限角色可用（角色门禁见权限用例），保持原始展示；
        # 旧库 team_member 整行隐藏且不进入表行数，迁移提示走既有 note/A2UI 文本块；
        # 对话写表单预填/规格只带配额字段与 scope_kind/scope_id，不携带跨范围归属/来源字段。
        forbidden_attr_keys = {
            "team_id", "team_name", "project_id", "project_name", "default_project_id",
            "owner", "owner_id", "subject_id", "subject_name", "organization_id",
            "org_id", "org_name", "user_name",
        }
        all_member_ids = {
            "tm-a:u1", "tm-a:u2", "tm-a2:u1", "tm-a:u-dm", "tm-a:u-nomem",
            "tm-b:u1", "tm-indep:u1", "tm-off:u1", "tm-missing:u1",
        }
        raw_markers = ("tm-a:u1", "tm-b:u1", "tm-indep:u1", "tm-off:u1", "tm-missing:u1")

        # list_quotas：内部不受限角色原始展示全部团队成员预算行（含跨组织/独立/停用/缺失团队）。
        result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(result.get("ok"), result)
        member_rows = [row for row in result["policies"] if row["scope_kind"] == "team_member"]
        self.assertEqual({row["scope_id"] for row in member_rows}, all_member_ids, "list_quotas 保持原始展示")
        self.assertEqual(len(result["policies"]), 17, "list_quotas 策略计数不变")
        for row in result["policies"]:
            self.assertFalse(forbidden_attr_keys & set(row.keys()), "list_quotas 行不携带归属/来源字段")
        dumped = json.dumps(result, ensure_ascii=False)
        for needle in raw_markers:
            self.assertIn(needle, dumped, f"内部不受限 list_quotas 原始展示 {needle}")

        # A2UI 配额表：行数与可见策略一致、原样展示 scope_id、无迁移提示文本块。
        blocks, diag = chat_a2ui.blocks_for_tool("list_quotas", result, "p485d3")
        self.assertEqual(diag, [])
        self.assertEqual(len(blocks[0]["rows"]), 17, "A2UI 配额表行数与策略计数一致")
        table_text = json.dumps(blocks[0]["rows"], ensure_ascii=False)
        for needle in raw_markers:
            self.assertIn(needle, table_text, f"内部不受限 A2UI 原始展示 {needle}")
        for row in blocks[0]["rows"]:
            self.assertFalse(set(row) & forbidden_attr_keys, "A2UI 行不新增归属/来源字段")
        self.assertFalse(
            any(block.get("component") == "Text" and "admin migrate --keys" in str(block.get("text") or "") for block in blocks),
            "正常库 A2UI 不出现迁移提示",
        )

        # 旧身份库：team_member 整行隐藏、其他作用域计数不变；A2UI 不计入隐藏行；迁移提示只在既有文本块。
        old_path = self._old_keys_db("old-485-attribution-tools.db", drop=("team_memberships",))
        with mock.patch.object(main, "KEYS_DB", str(old_path)):
            old_result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(old_result.get("ok"), old_result)
        old_non_member = [row for row in old_result["policies"] if row["scope_kind"] != "team_member"]
        self.assertEqual(len(old_non_member), 8, "旧库其他作用域行数不变（17 - 9 条团队成员预算）")
        self.assertFalse([row for row in old_result["policies"] if row["scope_kind"] == "team_member"])
        old_blocks, old_diag = chat_a2ui.blocks_for_tool("list_quotas", old_result, "p485d3")
        self.assertEqual(old_diag, [])
        self.assertEqual(len(old_blocks[0]["rows"]), 8, "旧库 A2UI 表行数与可见策略一致")
        old_table_text = json.dumps(old_blocks[0]["rows"], ensure_ascii=False)
        for needle in raw_markers:
            self.assertNotIn(needle, old_table_text, f"旧库 A2UI 不展示隐藏的团队成员预算 {needle}")
        old_message = str(old_result.get("note") or "")
        self.assertIn("admin migrate --keys", old_message, "迁移提示写入既有 note")
        for row in old_result["policies"]:
            self.assertFalse(forbidden_attr_keys & set(row.keys()), "旧库行不携带归属/来源字段")
        self.assertTrue(
            any(
                block.get("component") == "Text" and "admin migrate --keys" in str(block.get("text") or "")
                for block in old_blocks
            ),
            "旧库迁移提示由 A2UI 既有文本块渲染",
        )

        # 对话写表单预填/提案：跨组织 tm-b:u1 与独立团队 tm-indep:u1 保持原始 scope_id（写权限仅内部不受限角色），
        # 只返回配额字段与范围，不附加归属/来源字段；表单规格字段集合也不含归属/来源字段。
        for scope_id in ("tm-a:u1", "tm-b:u1", "tm-indep:u1"):
            with self.subTest(scope_id=scope_id):
                values, err = v12.prefill_quota_upsert({"scope_kind": "team_member", "scope_id": scope_id})
                self.assertIsNone(err)
                self.assertIsNotNone(values)
                values = values or {}
                self.assertEqual(values["scope_kind"], "team_member")
                self.assertEqual(values["scope_id"], scope_id, "预填保持原始 scope_id")
                self.assertFalse(forbidden_attr_keys & set(values.keys()), "预填值不携带归属/来源字段")
                proposed = chat_write.propose("quota_upsert", {"scope_kind": "team_member", "scope_id": scope_id})
                self.assertTrue(proposed.get("ok"), proposed)
                field_names = {field["name"] for field in proposed["form"]["fields"]}
                self.assertFalse(forbidden_attr_keys & field_names, "对话配额表单字段不含归属/来源字段")
                self.assertIn("scope_kind", field_names)
                self.assertIn("scope_id", field_names)
        remove_values, remove_err = v12.prefill_quota_remove({"scope_kind": "team_member", "scope_id": "tm-b:u1"})
        self.assertIsNone(remove_err)
        self.assertEqual(set(remove_values), {"scope_kind", "scope_id"}, "移除表单只带范围类型与对象编号")
        self.assertEqual(remove_values["scope_id"], "tm-b:u1")
        remove_proposed = chat_write.propose("quota_remove", {"scope_kind": "team_member", "scope_id": "tm-b:u1"})
        self.assertTrue(remove_proposed.get("ok"), remove_proposed)
        remove_field_names = {field["name"] for field in remove_proposed["form"]["fields"]}
        self.assertEqual(remove_field_names, {"scope_kind", "scope_id"}, "移除表单字段不含归属/来源字段")

        # 非法 scope_id 拒绝文案只提示格式并回显用户提交值，不拼入其他范围/归属标识。
        detailed = validate_detailed(
            "quota_upsert", {"scope_kind": "team_member", "scope_id": "tm-a"}, chat_write.WRITE_KINDS
        )
        scope_errors = [item for item in detailed if item.get("field") == "scope_id"]
        self.assertTrue(scope_errors)
        message = " ".join(str(item.get("message") or "") for item in scope_errors)
        self.assertIn("团队成员", message)
        for foreign in ("tm-b", "tm-indep", "project_id", "owner", "subject_id", "team_name", "project_name"):
            self.assertNotIn(foreign, message, f"拒绝文案不拼入范围外归属标识/字段：{foreign}")


    def test_ac4_chat_propose_quota_requires_quota_write_and_denial_no_scope_id_leak(self):
        # 设计补充（a75e9213 审核 8290330324）：对话写表单 propose_quota_upsert / propose_quota_remove
        # 与 list_quotas 工具仅内部不受限角色按对应动作可用；无 quota.write 调用被拒不回显
        # scope_id、策略内容或范围外标识；预填保持原始 scope_id 且不携带归属/来源字段。
        allowed_write_roles = {"platform_admin", "cost_admin"}
        internal_chat_roles = {"platform_admin", "ops", "cost_admin", "internal_readonly"}
        for role in (
            "platform_admin", "cost_admin", "ops", "internal_readonly",
            "internal_member", "org_admin", "org_member",
        ):
            with self.subTest(role=role):
                write_expected = role in allowed_write_roles
                for tool in ("propose_quota_upsert", "propose_quota_remove"):
                    self.assertEqual(
                        chat_routes._tool_allowed(role, tool, {}), write_expected,
                        f"{role} 对话配额写表单工具权限按 quota.write 口径",
                    )
                tool_names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
                for tool in ("propose_quota_upsert", "propose_quota_remove"):
                    self.assertEqual(
                        tool in tool_names, write_expected,
                        f"{role} 对话工具清单中的配额写表单与 quota.write 一致",
                    )
                self.assertEqual(
                    chat_routes._tool_allowed(role, "list_quotas", {}),
                    role in internal_chat_roles,
                    f"{role} list_quotas 仅内部不受限角色可用",
                )

        before = self._all_quota_rows()
        for role in ("ops", "internal_readonly", "internal_member", "org_admin", "org_member"):
            for tool, args in (
                ("propose_quota_upsert", {"scope_kind": "team_member", "scope_id": "tm-b:u1", "max_requests": "10"}),
                ("propose_quota_remove", {"scope_kind": "team_member", "scope_id": "tm-b:u1"}),
            ):
                with self.subTest(denied_role=role, tool=tool):
                    result = chat_routes.run_tool(tool, args, role=role)
                    self.assertEqual(result, {"ok": False, "error": "当前账号没有该工具权限"})
                    dumped = json.dumps(result, ensure_ascii=False)
                    for leak in (
                        "tm-b", "tm-b:u1", "其他组织成员预算-485", "max_requests",
                        PLAIN_SENTINEL, KEY_HASH_SENTINEL,
                    ):
                        self.assertNotIn(leak, dumped, f"无写权限对话工具拒绝文案不得回显 {leak}")
        self.assertEqual(self._all_quota_rows(), before, "无写权限对话表单预填被拒零落库")

        # 有写权限的内部角色（cost_admin）可预填；保持原始 scope_id，不携带归属/来源字段。
        ok = chat_routes.run_tool(
            "propose_quota_upsert",
            {"scope_kind": "team_member", "scope_id": "tm-b:u1"},
            role="cost_admin",
        )
        self.assertTrue(ok.get("ok"), ok)
        self.assertEqual(ok["prefill"]["scope_id"], "tm-b:u1", "有写权限角色预填保持原始 scope_id")
        self.assertFalse(
            {"team_id", "team_name", "project_id", "project_name", "owner", "subject_id", "organization_id"}
            & set(ok["prefill"].keys()),
            "预填值不携带归属/来源字段",
        )


class TeamMemberBudgetRoutes485Tests(_BaseData485, unittest.IsolatedAsyncioTestCase):
    """路由与写链路：plan/apply/重放、权限、/api/quotas、旧库 503 与带状态读取。"""

    async def asyncSetUp(self) -> None:
        self._prepare_databases()
        self.store = AuthStore(self.admin)
        self.perm = PermissionStore(self.admin)
        self.accounts: dict[str, str] = {}
        self.roles: dict[str, str] = {}
        plan = [
            ("root", "platform_admin"),
            ("cost", "cost_admin"),
            ("ops", "ops"),
            ("readonly", "internal_readonly"),
            ("orgadmin", "org_admin"),
            ("orgmember", "org_member"),
            ("intmember", "internal_member"),
            ("otherorg", "org_admin"),
            ("nobind", "org_admin"),
        ]
        for login, role in plan:
            account, invite = self.store.create_account(login, "internal", login.title(), created_by="bootstrap")
            self.store.accept_invite(invite["token"], PASSWORD)
            self.accounts[login] = account["id"]
            self.roles[account["id"]] = role
            self.perm.set_role(account["id"], role, updated_by="test")
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES "
                "(?, 'org-a', 'org_admin', 1),"
                "(?, 'org-a', 'org_member', 1),"
                "(?, 'org-a', 'org_member', 1),"
                "(?, 'org-b', 'org_admin', 1)",
                (
                    self.accounts["orgadmin"],
                    self.accounts["orgmember"],
                    self.accounts["intmember"],
                    self.accounts["otherorg"],
                ),
            )
            conn.execute(
                "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?, ?, 'user', 1)",
                ("tm-a", self.accounts["orgmember"]),
            )
            conn.commit()
        finally:
            conn.close()
        # 用量：只统计该成员在本团队的调用（用于 /api/quotas 同源余量口径）。
        day = _utc_today()
        conn = sqlite3.connect(self.usage)
        try:
            conn.executemany(
                "INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, "
                "provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, "
                "not_captured, last_ts, user_id, team_id, agent_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (day, "org-a", "internal", "p-a", "", "k-tm", "m-alpha", "deepseek", "e-alpha", 200, 3, 0, 0, 10, 5, 0, 0, day + "T00:00:00Z", "u1", "tm-a", ""),
                    (day, "org-a", "internal", "p-a2", "", "k-other-team", "m-alpha", "deepseek", "e-alpha", 200, 7, 0, 0, 20, 5, 0, 0, day + "T00:00:00Z", "u1", "tm-a2", ""),
                    (day, "org-a", "internal", "p-a", "", "k-other-member", "m-alpha", "deepseek", "e-alpha", 200, 5, 0, 0, 30, 5, 0, 0, day + "T00:00:00Z", "u2", "tm-a", ""),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        self.current_login = "root"
        self.ctx = self._ctx_for("root")
        self.admin_calls: list[dict] = []
        self.replay_apply = False
        self.impact = {"available": True, "model_groups": [], "organizations": []}

        async def fake_run_admin(doc, plan_only):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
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
                "change_id": doc.get("change_id") or "c_test_485",
                "replayed": bool(not plan_only and self.replay_apply),
                "changes": [] if (not plan_only and self.replay_apply) else changes,
                "reload_required": self._reload_required(doc),
                "errors": [],
                "notes": ["内容与上次一致，按幂等重放处理"] if (not plan_only and self.replay_apply) else [],
            }
            return (0, report, None, None)

        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
        self.record_reload = mock.AsyncMock()
        started = len(self.patches)
        self.patches.extend([
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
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
        ])
        for patcher in self.patches[started:]:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self._stop_databases()

    def _ctx_for(self, login: str) -> dict:
        return {
            "account_id": self.accounts[login],
            "login_name": login,
            "display_name": login,
            "kind": "internal",
            "session_id": "sess-485-" + login,
        }

    def _as(self, login: str) -> None:
        self.current_login = login
        self.ctx = self._ctx_for(login)

    def _apply_doc(self, doc: dict) -> None:
        conn = sqlite3.connect(self.registry)
        try:
            for op in doc.get("ops") or []:
                if not isinstance(op, dict):
                    continue
                name = str(op.get("op") or "")
                if name == "quota.upsert":
                    conn.execute(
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
                    conn.execute(
                        "DELETE FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
                        (op.get("scope_kind"), op.get("scope_id")),
                    )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _reload_required(doc: dict) -> bool:
        for op in doc.get("ops") or []:
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or "")
            if name in ("quota.upsert", "quota.remove"):
                if str(op.get("scope_kind") or "") not in ("org", "key", TEAM_MEMBER_REALTIME):
                    return True
            elif name.startswith("org.") or name.startswith("key."):
                continue
            else:
                return True
        return False

    async def _plan(self, op: dict, reason: str = "测试 485", form: dict | None = None):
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

    async def test_ac1_team_member_page_chat_same_op_plan_apply_no_reload_and_cancel_reauth_zero_change(self):
        self._as("cost")
        before_target = self._quota_row("team_member", "tm-a:u1")
        before_other_team = self._quota_row("team_member", "tm-a2:u1")
        before_other_member = self._quota_row("team_member", "tm-a:u2")
        before_all = self._all_quota_rows()

        set_op = {
            "op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1",
            "period": "month", "max_requests": 180, "max_tokens": 180000, "max_amount_micros": 15_000_000,
            "rpm": 18, "tpm": 180, "concurrency": 5, "limit_mode": "hard", "overage_action": "reject",
            "reason": "成员预算-485",
        }
        chat_form = {
            "kind": "quota_upsert",
            "values": {
                "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month",
                "max_requests": "180", "max_tokens": "180000", "max_amount": "15",
                "rpm": "18", "tpm": "180", "concurrency": "5", "limit_mode": "hard",
                "overage_action": "reject", "reason": "成员预算-485",
            },
        }
        plan = await self._plan(set_op, reason="设置团队成员预算", form=chat_form)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        self.assertFalse(body["report"]["reload_required"], "团队成员预算免重载")
        self.assertEqual(body["confirm"]["reload"], "不需要重载")
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["quota.upsert"])
        sent = self.admin_calls[-1]["doc"]["ops"][0]
        self.assertEqual(sent, set_op, "页面与对话产出的同一 quota.upsert 操作原样进网关（整数微美元）")
        token = body["change_token"]
        self.assertEqual(self._quota_row("team_member", "tm-a:u1"), before_target, "计划阶段不落库")
        self.assertEqual(self._all_quota_rows(), before_all)

        # 取消：零变化、不重载。
        main._plans.pop(token, None)
        cancelled = await self._apply(token)
        self.assertEqual(cancelled.status_code, 422, cancelled.text)
        self.assertEqual(self._quota_row("team_member", "tm-a:u1"), before_target)
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        # 缺/错二次验证：零变化、不重载。
        plan2 = await self._plan(set_op)
        token2 = plan2.json()["change_token"]
        missing = await self._apply(token2)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(self._quota_row("team_member", "tm-a:u1"), before_target)
        wrong = await self._reauth(token2, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(self._quota_row("team_member", "tm-a:u1"), before_target)
        self.assertEqual(len([c for c in self.admin_calls if not c["plan_only"]]), 0)

        # 正确二次验证：落库一次、不重载、不写重载审计，不动其他成员/其他团队预算。
        issued = await self._reauth(token2, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        applied = await self._apply(token2, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertFalse(applied.json()["reload"]["called"])
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        row = self._quota_row("team_member", "tm-a:u1")
        self.assertEqual(
            (row["period"], row["max_requests"], row["max_tokens"], row["max_amount_micros"],
             row["rpm"], row["tpm"], row["concurrency"], row["limit_mode"], row["overage_action"], row["reason"]),
            ("month", 180, 180000, 15_000_000, 18, 180, 5, "hard", "reject", "成员预算-485"),
        )
        self.assertEqual(self._quota_row("team_member", "tm-a2:u1"), before_other_team, "不影响该成员在其他团队的预算")
        self.assertEqual(self._quota_row("team_member", "tm-a:u2"), before_other_member, "不影响同团队其他成员预算")
        apply_calls = [c for c in self.admin_calls if not c["plan_only"]]
        self.assertEqual(len(apply_calls), 1)
        self.assertEqual([op["op"] for op in apply_calls[0]["doc"]["ops"]], ["quota.upsert"])
        audit_raw = json.dumps(apply_calls, ensure_ascii=False)
        for forbidden in ("password", "reauth_token", "key_hash", "secret", PLAIN_SENTINEL):
            self.assertNotIn(forbidden, audit_raw)

        # 修改、放宽、清空（留空继承）与移除：全部免重载，不重载不写重载审计。
        modify = {**set_op, "max_requests": 300, "max_tokens": 250000, "max_amount_micros": 25_000_000, "rpm": 30, "tpm": 300, "concurrency": 6, "limit_mode": "soft", "overage_action": "alert", "reason": "放宽成员预算-485"}
        applied_mod, body_mod = await self._apply_quota_op(modify)
        self.assertEqual(applied_mod.status_code, 200, applied_mod.text)
        self.assertEqual(body_mod["confirm"]["reload"], "不需要重载")
        row_mod = self._quota_row("team_member", "tm-a:u1")
        self.assertEqual((row_mod["max_requests"], row_mod["max_amount_micros"], row_mod["limit_mode"], row_mod["reason"]), (300, 25_000_000, "soft", "放宽成员预算-485"))
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        cleared = {
            "op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month",
            "limit_mode": "soft", "overage_action": "alert", "reason": "清空成员预算-485",
        }
        applied_clear, body_clear = await self._apply_quota_op(cleared)
        self.assertEqual(applied_clear.status_code, 200, applied_clear.text)
        self.assertEqual(body_clear["confirm"]["reload"], "不需要重载")
        row_clear = self._quota_row("team_member", "tm-a:u1")
        for field in ("max_requests", "max_tokens", "max_amount_micros", "rpm", "tpm", "concurrency"):
            self.assertIsNone(row_clear[field], f"清空 {field} 应落库为 NULL（继承）")
        self.assertEqual(self.record_reload.await_count, 0)

        remove = {"op": "quota.remove", "scope_kind": "team_member", "scope_id": "tm-a:u1"}
        applied_remove, body_remove = await self._apply_quota_op(remove)
        self.assertEqual(applied_remove.status_code, 200, applied_remove.text)
        self.assertEqual(body_remove["confirm"]["reload"], "不需要重载")
        self.assertIsNone(self._quota_row("team_member", "tm-a:u1"))
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)
        self.assertEqual(self._quota_row("team_member", "tm-a2:u1"), before_other_team)
        self.assertEqual(self._quota_row("team_member", "tm-a:u2"), before_other_member)

    async def test_ac1_ac2_team_member_invalid_form_legacy_field_and_malformed_scope_id_rejected_zero_change(self):
        self._as("cost")
        before = self._all_quota_rows()
        spec = await self.client.get("/api/forms/quota_upsert")
        self.assertEqual(spec.status_code, 200, spec.text)
        fields = {field["name"]: field for field in spec.json()["fields"]}
        self.assertIn("team_member", json.dumps(fields["scope_kind"], ensure_ascii=False), "表单范围枚举含团队成员")
        hint = " ".join(str(fields["scope_id"].get(key) or "") for key in ("label", "placeholder", "help", "description"))
        self.assertRegex(hint, r"团队编号[:：]用户编号|team_id:user_id", "表单 scope_id 提示团队编号:用户编号")

        valid_values = {"scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_amount": "0.00", "max_requests": "0"}
        ok = await self.client.post("/api/forms/validate", json={"kind": "quota_upsert", "values": valid_values})
        self.assertEqual(ok.status_code, 200, ok.text)

        for bad in ("tm-a", ":u1", "tm-a:", "a:b:c", "tm-a:u 1"):
            with self.subTest(bad_scope_id=bad):
                resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "quota_upsert", "values": {**valid_values, "scope_id": bad}},
                )
                self.assertEqual(resp.status_code, 422, resp.text)
                body = resp.json()
                self.assertEqual(body.get("error"), "form_validation_failed")
                scope_errors = [item for item in body.get("errors", []) if item.get("field") == "scope_id"]
                self.assertTrue(scope_errors, body)
                message = " ".join(str(item.get("message") or "") for item in scope_errors)
                self.assertIn("团队成员", message)
                self.assertRegex(message, r"团队编号[:：]用户编号|team_id:user_id")
                remove_resp = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "quota_remove", "values": {"scope_kind": "team_member", "scope_id": bad}},
                )
                self.assertEqual(remove_resp.status_code, 422, remove_resp.text)
                self.assertEqual(remove_resp.json().get("error"), "form_validation_failed")

        for bad_values in (
            {**valid_values, "max_requests": "-2"},
            {**valid_values, "max_amount": "1.0000001"},
            {**valid_values, "max_amount_micros": "5000000"},
        ):
            with self.subTest(bad_values=bad_values):
                resp = await self.client.post("/api/forms/validate", json={"kind": "quota_upsert", "values": bad_values})
                self.assertEqual(resp.status_code, 422, resp.text)
                self.assertEqual(resp.json().get("error"), "form_validation_failed")

        # plan 带非法 form：form_validation_failed，零落库、不进网关。
        denied = await self._plan(
            {"op": "quota.upsert"},
            form={"kind": "quota_upsert", "values": {**valid_values, "scope_id": "tm-a"}},
        )
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertEqual(denied.json().get("error"), "form_validation_failed")
        self.assertIsNone(denied.json().get("change_token"))
        self.assertEqual(self.admin_calls, [])
        self.assertEqual(main._plans, {})
        self.assertEqual(self._all_quota_rows(), before, "非法输入零落库")

        # plan 直传非法 scope_id：预览拒绝、文案修正错字并给格式提示。
        malformed = await self._plan(
            {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a", "period": "month", "max_requests": 10}
        )
        self.assertEqual(malformed.status_code, 422, malformed.text)
        body = malformed.json()
        self.assertEqual(body.get("error"), "change_document_rejected")
        detail = str(body.get("detail") or "")
        self.assertIn("团队成员", detail)
        self.assertNotIn("团队成 scope_id", detail)
        self.assertRegex(detail, r"团队编号[:：]用户编号|team_id:user_id")
        self.assertEqual(self.admin_calls, [])
        self.assertEqual(self._all_quota_rows(), before)

        # 合法范围配置预览通过（不应用），零落库。
        legal = {
            "op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1",
            "period": "month", "max_requests": 300, "max_tokens": 600000, "max_amount_micros": 15_000_000,
            "rpm": 70, "tpm": 700, "concurrency": 7, "limit_mode": "hard", "overage_action": "reject",
            "reason": "合法成员预算-485",
        }
        planned = await self._plan(legal)
        self.assertEqual(planned.status_code, 200, planned.text)
        self.assertTrue(planned.json()["report"]["ok"])
        self.assertEqual(planned.json()["confirm"]["reload"], "不需要重载")
        self.assertEqual(self._all_quota_rows(), before, "预览通过不落库")

    async def test_ac2_team_member_object_disabled_and_old_identity_plan_rejected_zero_change(self):
        self._as("cost")
        before = self._all_quota_rows()
        for action, scope_id, expected in (
            ("upsert", "tm-missing:u1", "团队不存在"),
            ("remove", "tm-missing:u1", "团队不存在"),
            ("upsert", "tm-off:u1", "团队已停用"),
            ("remove", "tm-off:u1", "团队已停用"),
            ("upsert", "tm-a:u-off", "用户已停用"),
            ("remove", "tm-a:u-off", "用户已停用"),
            ("upsert", "tm-a:u-nomem", "团队成员关系不存在"),
            ("remove", "tm-a:u-nomem", "团队成员关系不存在"),
            ("upsert", "tm-a:u-dm", "团队成员关系已停用"),
            ("remove", "tm-a:u-dm", "团队成员关系已停用"),
        ):
            with self.subTest(action=action, scope_id=scope_id):
                if action == "upsert":
                    op = {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": scope_id, "period": "month", "max_requests": 10}
                else:
                    op = {"op": "quota.remove", "scope_kind": "team_member", "scope_id": scope_id}
                denied = await self._plan(op)
                self.assertEqual(denied.status_code, 422, denied.text)
                body = denied.json()
                self.assertEqual(body.get("error"), "change_document_rejected")
                self.assertIn(expected, str(body.get("detail") or ""))
                self.assertIsNone(body.get("change_token"))
        self.assertEqual(self.admin_calls, [], "对象/关系拒绝不进入网关")
        self.assertEqual(main._plans, {})
        self.assertEqual(self._all_quota_rows(), before, "对象/关系拒绝零落库")
        self.assertIsNotNone(self._quota_row("team_member", "tm-a:u-dm"), "停用对象上的孤儿预算不被清理")

        for label, old_path in (
            ("missing-team-memberships", self._old_keys_db("old-485-plan-memberships.db", drop=("team_memberships",))),
            ("missing-users", self._old_keys_db("old-485-plan-users.db", drop=("users",))),
            ("missing-enabled-column", self._old_keys_db("old-485-plan-enabled.db", missing_enabled=True)),
        ):
            with self.subTest(old_identity=label), mock.patch.object(main, "KEYS_DB", str(old_path)):
                for op in (
                    {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_requests": 10},
                    {"op": "quota.remove", "scope_kind": "team_member", "scope_id": "tm-a:u1"},
                ):
                    denied = await self._plan(op)
                    self.assertEqual(denied.status_code, 422, denied.text)
                    body = denied.json()
                    self.assertEqual(body.get("error"), "change_document_rejected")
                    detail = str(body.get("detail") or "")
                    self.assertIn("身份库缺少新身份模型表或列", detail)
                    self.assertIn("admin migrate --keys", detail)
                    self.assertNotIn("用户不存在", detail)
                other = await self._plan(
                    {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 1000}
                )
                self.assertEqual(other.status_code, 200, other.text)
        self.assertEqual(self._all_quota_rows(), before, "旧库/非法拒绝零落库")
        self.assertEqual(self.record_reload.await_count, 0)

    async def test_ac3_team_member_replay_and_mixed_non_realtime_reload_semantics(self):
        self._as("root")
        member_op = {
            "op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1",
            "period": "month", "max_requests": 150, "max_amount_micros": 15_000_000,
            "limit_mode": "hard", "overage_action": "reject", "reason": "重放成员预算-485",
        }
        applied, body = await self._apply_quota_op(member_op)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(body["confirm"]["reload"], "不需要重载")
        self.assertFalse(applied.json()["report"]["reload_required"])
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        self.replay_apply = True
        try:
            plan = await self._plan(member_op)
            self.assertEqual(plan.status_code, 200, plan.text)
            token = plan.json()["change_token"]
            issued = await self._reauth(token, PASSWORD)
            replay = await self._apply(token, issued.json()["reauth_token"])
            self.assertEqual(replay.status_code, 200, replay.text)
            report = replay.json()["report"]
            self.assertTrue(report["replayed"])
            self.assertFalse(report["reload_required"], "幂等重放保留团队成员工免重载结果")
            self.assertFalse(replay.json()["reload"]["called"])
            self.assertEqual(self.gateway_reload.await_count, 0)
            self.assertEqual(self.record_reload.await_count, 0)
        finally:
            self.replay_apply = False

        # 混合团队成员 + 非实时作用域（团队）：整份仍要求重载并触发重载与重载审计。
        mixed_ops = [
            member_op,
            {"op": "quota.upsert", "scope_kind": "team", "scope_id": "tm-a", "period": "month", "max_requests": 400},
        ]
        plan = await self.client.post("/api/change/plan", json={"ops": mixed_ops, "reason": "混合作用域-485"})
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["report"]["reload_required"], "混合非实时作用域仍要求重载")
        self.assertEqual(plan_body["confirm"]["reload"], "需要，应用后会自动重载")
        token = plan_body["change_token"]
        issued = await self._reauth(token, PASSWORD)
        applied_mixed = await self._apply(token, issued.json()["reauth_token"])
        self.assertEqual(applied_mixed.status_code, 200, applied_mixed.text)
        self.assertTrue(applied_mixed.json()["report"]["reload_required"])
        self.assertTrue(applied_mixed.json()["reload"]["called"])
        self.assertEqual(self.gateway_reload.await_count, 1)
        self.assertEqual(self.record_reload.await_count, 1)

    async def test_ac4_team_member_permissions_denied_roles_and_cross_scope_zero_change(self):
        before = self._all_quota_rows()
        allowed_roles = {"platform_admin", "cost_admin"}
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly", "internal_member", "org_admin", "org_member"):
            with self.subTest(role=role):
                decision = perm.evaluate(role, "quota.write")
                self.assertEqual(decision.allowed, role in allowed_roles, f"{role} 配额写权限口径不变")
        self.assertEqual(
            [action for action, _, _ in perm.ACTION_ROWS if action in ("quota.write", "quota.request")],
            ["quota.write", "quota.request"],
            "权限动作定义不变",
        )
        self.assertIn("quota.upsert", main.SENSITIVE_CHANGE_OPS)
        self.assertIn("quota.remove", main.SENSITIVE_CHANGE_OPS)
        self.assertEqual(perm.READ_TOOL_ACTIONS["list_quotas"], "usage.summary.read", "list_quotas 动作映射不变")
        for role in ("org_admin", "org_member", "internal_member"):
            self.assertFalse(perm.evaluate(role, "chat.use").allowed, f"{role} 无对话入口")
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(perm.evaluate(role, "chat.use").allowed)

        for login in ("ops", "readonly", "orgadmin", "orgmember", "intmember"):
            self._as(login)
            with self.subTest(login=login):
                for op in (
                    {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_requests": 10},
                    {"op": "quota.remove", "scope_kind": "team_member", "scope_id": "tm-a:u1"},
                ):
                    denied = await self._plan(op)
                    self.assertEqual(denied.status_code, 403, denied.text)
                    self.assertEqual(denied.json().get("error"), "forbidden")
                    self.assertEqual(denied.json().get("action"), "quota.write")
                for kind in ("quota_upsert", "quota_remove"):
                    spec = await self.client.get("/api/forms/" + kind)
                    self.assertEqual(spec.status_code, 403, spec.text)
                    self.assertEqual(spec.json().get("action"), "quota.write")
        self.assertEqual(self.admin_calls, [])
        self.assertEqual(main._plans, {})
        self.assertEqual(self._all_quota_rows(), before, "无写权限直提零变化")

        # 成本管理员可写成员预算。
        self._as("cost")
        allowed = await self._plan(
            {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_requests": 300}
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["confirm"]["reload"], "不需要重载")

    async def test_ac4_quotas_endpoint_scope_ruling_a_old_identity_503_and_note(self):
        self._as("root")
        root_resp = await self.client.get("/api/quotas")
        self.assertEqual(root_resp.status_code, 200, root_resp.text)
        root_body = root_resp.json()
        root_scopes = {(p["scope_kind"], p["scope_id"]) for p in root_body["policies"]}
        self.assertIn(("team_member", "tm-a:u1"), root_scopes)
        self.assertIn(("team_member", "tm-b:u1"), root_scopes)
        self.assertNotIn("admin migrate --keys", str(root_body.get("note") or ""), "正常库 note 不出现迁移提示")

        by_scope = {(p["scope_kind"], p["scope_id"]): p for p in root_body["policies"]}
        self.assertEqual(by_scope[("team_member", "tm-a:u1")]["usage"]["requests"], 3, "只计该成员在本团队的调用")
        self.assertEqual(by_scope[("team_member", "tm-a2:u1")]["usage"]["requests"], 7, "同成员其他团队不串数")
        self.assertEqual(by_scope[("team_member", "tm-a:u2")]["usage"]["requests"], 5, "同团队其他成员不串数")
        self.assertIn("remaining", by_scope[("team_member", "tm-a:u1")])
        self.assertIn("used_percent", by_scope[("team_member", "tm-a:u1")])
        self.assertIn("expected_exhaust_at", by_scope[("team_member", "tm-a:u1")])
        self.assertNotIn("max_amount", by_scope[("team_member", "tm-a:u1")], "读取接口仍用 max_amount_micros，不新增美元字段")

        for login in ("ops", "readonly"):
            self._as(login)
            with self.subTest(login=login):
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 200, resp.text)
                scopes = {(p["scope_kind"], p["scope_id"]) for p in resp.json()["policies"]}
                self.assertIn(("team_member", "tm-a:u1"), scopes)
                self.assertIn(("team_member", "tm-b:u1"), scopes)

        for login, must_have, must_not in (
            ("orgadmin", {("team_member", "tm-a:u1"), ("team_member", "tm-a2:u1")}, {("team_member", "tm-b:u1"), ("team_member", "tm-indep:u1"), ("team_member", "tm-missing:u1"), ("org", "org-b")}),
            ("orgmember", {("team_member", "tm-a:u1"), ("team_member", "tm-a2:u1")}, {("team_member", "tm-b:u1"), ("team_member", "tm-indep:u1"), ("org", "org-b")}),
            ("intmember", {("team_member", "tm-a:u1"), ("team_member", "tm-a2:u1")}, {("team_member", "tm-b:u1"), ("org", "org-b")}),
            ("otherorg", {("team_member", "tm-b:u1")}, {("team_member", "tm-a:u1"), ("team_member", "tm-a2:u1"), ("org", "org-a")}),
        ):
            self._as(login)
            with self.subTest(login=login):
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 200, resp.text)
                scopes = {(p["scope_kind"], p["scope_id"]) for p in resp.json()["policies"]}
                self.assertTrue(must_have.issubset(scopes), f"{login} 缺可见团队成员预算：{must_have - scopes}")
                self.assertFalse(must_not & scopes, f"{login} 露出范围外策略：{must_not & scopes}")
                dumped = resp.text
                for foreign in ("tm-b:u1", "tm-indep:u1", "tm-missing:u1") if login != "otherorg" else ("tm-a:u1", "tm-a2:u1", "tm-indep:u1"):
                    self.assertNotIn('"' + foreign + '"', dumped)

        self._as("nobind")
        nobind = await self.client.get("/api/quotas")
        self.assertEqual(nobind.status_code, 403, nobind.text)
        self.assertEqual(nobind.json().get("error"), "forbidden")
        self.assertNotIn("policies", nobind.json(), "无绑定失败关闭，不返回任何策略")

        # 正常库用户/团队详情可用（旧库 503 的对照）。
        self._as("root")
        self.assertEqual((await self.client.get("/api/users/u1")).status_code, 200)
        self.assertEqual((await self.client.get("/api/teams/tm-a")).status_code, 200)

        # 旧身份库未就绪：/api/quotas 不含 team_member、note 有迁移提示、其他作用域照常；
        # 用户/团队详情沿用 503 identity_model_not_ready 与迁移提示；团队成员工配置预览拒绝零写入。
        old_path = self._old_copy_of_current_keys("old-485-routes-copy.db", drop=("team_memberships",))
        before = self._all_quota_rows()
        for login in ("root", "orgadmin"):
            self._as(login)
            with self.subTest(old_db=login), mock.patch.object(main, "KEYS_DB", str(old_path)):
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                scopes = {(p["scope_kind"], p["scope_id"]) for p in body["policies"]}
                self.assertFalse([item for item in scopes if item[0] == "team_member"], "旧库不返回团队成员预算")
                self.assertIn(("org", "org-a"), scopes, "其他作用域照常")
                if login == "root":
                    self.assertIn(("team", "tm-a"), scopes)
                note = str(body.get("note") or "")
                self.assertIn("配额计数为进程内近似值", note, "既有 note 保留")
                self.assertIn("admin migrate --keys", note, "迁移提示写入既有 note")
                self.assertNotIn("migration_note", body, "不新增迁移提示字段")
                self.assertNotIn("team_member_note", body)
                self.assertNotIn(PLAIN_SENTINEL, resp.text)
                self.assertNotIn(KEY_HASH_SENTINEL, resp.text)

        self._as("root")
        with mock.patch.object(main, "KEYS_DB", str(old_path)):
            user_detail = await self.client.get("/api/users/u1")
            team_detail = await self.client.get("/api/teams/tm-a")
            denied = await self._plan(
                {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:u1", "period": "month", "max_requests": 10}
            )
        self.assertEqual(user_detail.status_code, 503, user_detail.text)
        self.assertEqual(user_detail.json().get("error"), "identity_model_not_ready")
        self.assertIn("admin migrate --keys", str(user_detail.json().get("detail") or ""))
        self.assertEqual(team_detail.status_code, 503, team_detail.text)
        self.assertEqual(team_detail.json().get("error"), "identity_model_not_ready")
        self.assertIn("admin migrate --keys", str(team_detail.json().get("detail") or ""))
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertIn("admin migrate --keys", str(denied.json().get("detail") or ""))
        self.assertEqual(self._all_quota_rows(), before, "旧库预览拒绝零写入")

        # 同源：/api/quotas 与 list_quotas 对 team_member 返回同一策略行。
        self._as("root")
        page = await self.client.get("/api/quotas")
        page_row = next(
            p for p in page.json()["policies"] if p["scope_kind"] == "team_member" and p["scope_id"] == "tm-a:u1"
        )
        tool = chat_tools.dispatch("list_quotas", {})
        tool_row = next(
            p for p in tool["policies"] if p["scope_kind"] == "team_member" and p["scope_id"] == "tm-a:u1"
        )
        for field in ("period", "max_requests", "max_tokens", "max_amount_micros", "rpm", "tpm", "concurrency",
                      "limit_mode", "overage_action", "usage", "used_percent", "remaining", "over_by"):
            self.assertEqual(tool_row[field], page_row[field], f"/api/quotas 与 list_quotas {field} 同源一致")


    async def test_ac4_quotas_visible_rows_cross_scope_attribution_hidden_and_counts_unchanged(self):
        # D-3 同根因（COO 2027-01-02 新规 + 设计补充）：/api/quotas 可见预算行内跨范围归属/来源字段口径。
        # 受限角色按所属团队绑定组织裁剪（裁决 8287297167）：范围外团队/项目整行隐藏，响应不出现
        # 范围外 team/project/org 标识，行内不携带 team_id/project_id/owner/subject_id/organization_id/
        # team_name/project_name 等字段；绑定组织内可见行（含同组织其他团队、停用团队、无组织归属成员）
        # 原样展示 scope_id，不按用户组织/项目二次收紧；可见性与计数不变；平台超管与内部不受限角色
        # 保持原始展示；无绑定失败关闭；受限角色直提 403 不回显 scope_id 或策略内容。
        forbidden_attr_keys = {
            "team_id", "team_name", "project_id", "project_name", "default_project_id",
            "owner", "owner_id", "subject_id", "subject_name", "organization_id",
            "org_id", "org_name", "user_name",
        }
        all_member_ids = {
            "tm-a:u1", "tm-a:u2", "tm-a2:u1", "tm-a:u-dm", "tm-a:u-nomem",
            "tm-b:u1", "tm-indep:u1", "tm-off:u1", "tm-missing:u1",
        }
        org_a_member_ids = {
            "tm-a:u1", "tm-a:u2", "tm-a2:u1", "tm-a:u-dm", "tm-a:u-nomem", "tm-off:u1",
        }

        def member_ids(body: dict) -> set[str]:
            return {row["scope_id"] for row in body["policies"] if row["scope_kind"] == "team_member"}

        def assert_rows_clean(resp_text: str, body: dict, forbidden_ids: tuple[str, ...], label: str) -> None:
            for row in body.get("policies", []):
                leaked = forbidden_attr_keys & set(row.keys())
                self.assertFalse(leaked, f"{label} 配额行不得携带归属/来源字段：{leaked}")
            for needle in forbidden_ids:
                self.assertNotIn(needle, resp_text, f"{label} 响应不得泄露范围外标识：{needle}")

        # 平台超管：原始展示全部 9 条团队成员预算行（含跨组织/独立团队/停用/缺失团队）与原始来源/理由。
        self._as("root")
        root_resp = await self.client.get("/api/quotas")
        self.assertEqual(root_resp.status_code, 200, root_resp.text)
        root_body = root_resp.json()
        self.assertEqual(member_ids(root_body), all_member_ids, "平台超管保持原始展示，团队成员预算计数不变")
        self.assertEqual(len(root_body["policies"]), 17, "平台超管可见策略计数不变")
        root_rows = {row["scope_id"]: row for row in root_body["policies"] if row["scope_kind"] == "team_member"}
        self.assertEqual(root_rows["tm-b:u1"]["reason"], "其他组织成员预算-485", "平台超管保持原始理由")
        self.assertEqual(root_rows["tm-a:u1"]["updated_by"], "root", "平台超管保持原始更新人字段")
        for row in root_body["policies"]:
            self.assertFalse(forbidden_attr_keys & set(row.keys()), "配额行不新增归属/来源字段")

        # 内部不受限角色（ops/readonly/cost）与平台超管同口径原始展示。
        for login in ("ops", "readonly", "cost"):
            self._as(login)
            with self.subTest(login=login):
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(member_ids(body), all_member_ids, f"{login} 内部不受限保持原始展示")
                self.assertEqual(len(body["policies"]), 17, f"{login} 可见策略计数不变")

        # 绑定 org-a 的角色（org_admin_a / org_member / internal_member）：仅见所属团队绑定组织内的成员预算，
        # 跨组织/独立/缺失团队整行隐藏；同组织其他团队、停用团队与无组织归属成员按裁决 A 原样展示；
        # 可见行数（6 条团队成员预算）与策略总数不变，用量与超管视图一致。
        forbidden_for_org_a = (
            "tm-b", "tm-b:u1", "tm-indep", "tm-indep:u1", "tm-missing", "tm-missing:u1",
            "tm-a-u-missing", "p-b", "org-b", "团队 B", "项目 B", "合作方",
        )
        expected_totals = {"orgadmin": 12, "orgmember": 12, "intmember": 12}
        for login in ("orgadmin", "orgmember", "intmember"):
            self._as(login)
            with self.subTest(login=login):
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                if login == "orgadmin":
                    admin_body = body
                self.assertEqual(
                    member_ids(body), org_a_member_ids,
                    f"{login} 成员预算按所属团队绑定组织裁剪（裁决 A，不按用户组织或项目二次收紧），可见性与计数不变",
                )
                self.assertEqual(len(body["policies"]), expected_totals[login], f"{login} 可见策略计数不变")
                assert_rows_clean(resp.text, body, forbidden_for_org_a, login)
                rows = {row["scope_id"]: row for row in body["policies"] if row["scope_kind"] == "team_member"}
                self.assertEqual(rows["tm-a:u-dm"]["scope_id"], "tm-a:u-dm", "可见团队内无组织归属成员按裁决 A 原样展示")
                self.assertEqual(rows["tm-a:u1"]["usage"]["requests"], 3, "可见行用量口径不变（tm-a:u1）")
                self.assertEqual(rows["tm-a2:u1"]["usage"]["requests"], 7, "同组织其他团队可见且用量不变（tm-a2:u1）")
                self.assertEqual(rows["tm-a:u1"]["reason"], "成员预算-485", "可见行既有理由/来源字段原样保留")

        # org_admin_b（org-b 绑定组织管理员）：只见 tm-b:u1 并原样展示（u1 属 org-a，按裁决 A 不二次收紧）。
        self._as("otherorg")
        other_resp = await self.client.get("/api/quotas")
        self.assertEqual(other_resp.status_code, 200, other_resp.text)
        other_body = other_resp.json()
        self.assertEqual(member_ids(other_body), {"tm-b:u1"}, "org_admin_b 仅见绑定组织团队预算，计数不变")
        self.assertEqual(len(other_body["policies"]), 3, "org_admin_b 可见策略计数不变（org-b + tm-b + tm-b:u1）")
        assert_rows_clean(
            other_resp.text, other_body,
            ("tm-a", "tm-a2", "tm-a:u1", "tm-off", "tm-indep", "tm-missing", "p-a", "org-a", "团队 A", "研发部", "独立团队"),
            "org_admin_b",
        )
        other_rows = {row["scope_id"]: row for row in other_body["policies"] if row["scope_kind"] == "team_member"}
        self.assertEqual(other_rows["tm-b:u1"]["reason"], "其他组织成员预算-485", "可见行原样展示")

        # 无绑定失败关闭：403 且不返回任何策略与归属标识。
        self._as("nobind")
        nobind = await self.client.get("/api/quotas")
        self.assertEqual(nobind.status_code, 403, nobind.text)
        self.assertEqual(nobind.json().get("error"), "forbidden")
        self.assertNotIn("policies", nobind.json(), "无绑定失败关闭，不返回任何策略")
        for needle in ("tm-a", "tm-b", "p-a", "org-a"):
            self.assertNotIn(needle, nobind.text, "失败关闭响应不泄露范围标识")

        # 旧身份库：team_member 整行隐藏（根账号也不例外），非 team_member 行数与内容不变；
        # 迁移提示只在既有 note；可见行仍不携带归属/来源字段。
        old_path = self._old_copy_of_current_keys("old-485-attribution-routes.db", drop=("team_memberships",))
        with mock.patch.object(main, "KEYS_DB", str(old_path)):
            self._as("root")
            root_old_resp = await self.client.get("/api/quotas")
            self._as("orgadmin")
            admin_old_resp = await self.client.get("/api/quotas")
        root_old = root_old_resp.json()
        admin_old = admin_old_resp.json()
        self.assertEqual(root_old_resp.status_code, 200, root_old_resp.text)
        self.assertEqual(admin_old_resp.status_code, 200, admin_old_resp.text)
        self.assertEqual(member_ids(root_old), set(), "旧库根账号也不返回团队成员预算")
        self.assertEqual(member_ids(admin_old), set(), "旧库绑定角色不返回团队成员预算")
        self.assertEqual(
            {row["scope_kind"] for row in root_old["policies"]},
            {row["scope_kind"] for row in root_body["policies"] if row["scope_kind"] != "team_member"},
            "旧库非 team_member 作用域集合不变",
        )
        self.assertEqual(
            len(root_old["policies"]),
            len([row for row in root_body["policies"] if row["scope_kind"] != "team_member"]),
            "旧库根账号非 team_member 行数不变（8 条）",
        )
        normal_admin_non_member = len([row for row in admin_body["policies"] if row["scope_kind"] != "team_member"])
        self.assertEqual(
            len(admin_old["policies"]),
            normal_admin_non_member,
            "旧库 orgadmin 非 team_member 行数不变（6 条）",
        )
        for body, label in ((root_old, "root"), (admin_old, "orgadmin")):
            note = str(body.get("note") or "")
            self.assertIn("admin migrate --keys", note, f"旧库 {label} 迁移提示写入既有 note")
            for row in body["policies"]:
                self.assertFalse(forbidden_attr_keys & set(row.keys()), f"旧库 {label} 行不携带归属/来源字段")
        assert_rows_clean(
            admin_old_resp.text, admin_old, ("tm-b", "tm-indep", "tm-missing", "p-b", "org-b"), "orgadmin-old-db"
        )

        # 受限角色直接提交成员预算写入：403 不回显 scope_id、策略内容或范围外标识；
        # 表单规格/校验接口同按 quota.write 拒绝且不回显范围标识。
        for login in ("ops", "readonly", "orgadmin", "orgmember", "intmember", "otherorg"):
            self._as(login)
            with self.subTest(denied_login=login):
                denied = await self._plan(
                    {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-b:u1", "period": "month", "max_requests": 10}
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "forbidden")
                self.assertEqual(denied.json().get("action"), "quota.write")
                for needle in ("tm-b", "tm-b:u1", "其他组织成员预算-485"):
                    self.assertNotIn(needle, denied.text, f"{login} 403 响应不得回显范围/策略内容：{needle}")
                self.assertNotIn("max_requests", denied.text)
                for kind in ("quota_upsert", "quota_remove"):
                    spec = await self.client.get("/api/forms/" + kind)
                    self.assertEqual(spec.status_code, 403, spec.text)
                    self.assertEqual(spec.json().get("action"), "quota.write")
                    self.assertNotIn("tm-b", spec.text)
                validate = await self.client.post(
                    "/api/forms/validate",
                    json={
                        "kind": "quota_upsert",
                        "values": {"scope_kind": "team_member", "scope_id": "tm-b:u1", "period": "month", "max_requests": "10"},
                    },
                )
                self.assertEqual(validate.status_code, 403, validate.text)
                self.assertEqual(validate.json().get("error"), "forbidden")
                self.assertEqual(validate.json().get("action"), "quota.write")
                for needle in ("tm-b", "tm-b:u1", "其他组织成员预算-485", "max_requests"):
                    self.assertNotIn(needle, validate.text, f"{login} 表单校验 403 响应不得回显：{needle}")
        self.assertEqual(self.admin_calls, [], "无写权限直提不进入网关")
        self.assertEqual(main._plans, {}, "无写权限直提不签发计划")
        self.assertEqual(self.record_reload.await_count, 0)


if __name__ == "__main__":
    unittest.main()
