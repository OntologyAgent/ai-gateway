"""议题 #483 团队目录按成员筛选与成员花费余量：测试方案配套单测（先失败；只写测试不改实现）。

对应 docs/test/483-团队目录按成员筛选与成员花费余量.md（AC-1 至 AC-3）。

- AC-1：/api/teams 与对话 list_teams 的 org / member / q 筛选、组合与清空、未知成员编号空结果、
  停用成员关系命中；organization_name 可读名与空名/缺列/独立团队回落；member_count（含停用关系）、
  project_count（可见项目，含可见范围内停用）、key_count（可见密钥，含停用）与详情清单一致；
  页面与对话同结果集同数值；A2UI 组织列可读名回落；受限角色计数按可见范围；旧库缺
  organizations.name 不报错；响应无凭据。
- AC-2：/api/teams/{id}、对话 team_detail 与 /api/quotas 同一 team_member 策略三处对照（业务用户含
  正常/超限/不限/继承/未配置）；花费只计成员在本团队的调用（其他团队与同队其他成员对照不串数）；
  周期跟随预算（month/day/total），未配置默认 month；未计价令牌单列；未配置预算仍显示花费；
  用量库不可用显示 unavailable、登记库不可用/缺配额表显示 unavailable、已配置但用量不可用保留上限；
  成员行批量读取无 N+1；详情与内嵌概览无明文/哈希/口令/令牌。
- AC-3：内部四角色与绑定角色（org_admin / org_member / 团队管理员 / internal_member）目录与详情范围；
  跨组织、独立团队、不存在统一 404 team_not_found 与对话同一句未找到；内嵌项目/密钥按既有
  display_project_ids / can_see_project_display / key_row_visible 口径裁剪且与可见计数、/api/keys、
  /api/projects 一致；团队管理员不另收窄目录；对话与页面同一裁剪；无绑定/失效/缺上下文失败关闭零数据；
  /api/chat/info 按角色动态含 team_detail 不写死绝对计数；T13：/api/quotas 的 team_member 策略按
  所属团队绑定组织范围裁剪（PD 2027-01-02 01:56 裁决 A，评论 8287297167），不按项目或团队二次收紧，
  跨组织/无绑定/无法证明归属隐藏。

夹具全部用临时 SQLite（TemporaryDirectory 收尾自清），不读 `.local/` 或 `keys/`；密钥只用测试哨兵；
时间用相对当前时刻生成（不写固定日历日期、不在模块级取当前日期）；断言使用本次夹具内的相对关系与
集合，不硬编码易漂移的全局总数。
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
from server.auth import bindings
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from tests.backend.portal_fixture import expected_chat_tool_count

HASH_SENTINEL = "SENTINEL-HASH-483-do-not-leak"
PREFIX_SENTINEL = "SENTINEL-PREFIX-483-do-not-leak"
PLAIN_SENTINEL = "SENTINEL-PLAIN-483-do-not-leak"

TEAM_LIST_FIELDS = {
    "id", "tenant_id", "organization_id", "organization_name", "name", "team_alias",
    "description", "enabled", "member_count", "project_count", "key_count",
}
MEMBER_FIELDS = {
    "user_id", "role", "enabled", "login_name", "display_name", "spend_micros",
    "spend_period", "spend_state", "unpriced_tokens", "budget_state", "budget",
}
BUDGET_FIELDS = {
    "period", "max_requests", "max_tokens", "max_amount_micros", "usage",
    "used_percent", "remaining", "over_by",
}
KEY_WHITELIST = {
    "id", "subject_id", "enabled", "user_id", "organization_id", "team_id",
    "project_id", "agent_id", "is_service_account", "status", "status_text",
}

ALL_TEAMS = {"tm-a1", "tm-a2", "tm-b1", "tm-b2", "tm-c1", "tm-free", "tm-ghost-org"}
ORG_A_TEAMS = {"tm-a1", "tm-a2"}
ORG_B_TEAMS = {"tm-b1", "tm-b2"}

INT_UNITS = 1_000_000


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _create_keys_db(path: Path, *, with_org_name: bool = True) -> None:
    org_name_col = ", name TEXT" if with_org_name else ""
    conn = sqlite3.connect(path)
    conn.executescript(
        f"""
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            enabled INTEGER NOT NULL{org_name_col}
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL,
            name TEXT
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
            enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
            name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
            enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT,
            project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT,
            enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, key_prefix TEXT, expires_at TEXT, created_at TEXT,
            note TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,
            agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    if with_org_name:
        conn.executescript(
            """
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部');
            INSERT INTO organizations VALUES ('org-b','t1','external',1,'合作方');
            INSERT INTO organizations VALUES ('org-c','t1','external',1,'');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-alice','t1','internal','alice','Alice',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-bob','t1','internal','bob','Bob',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-carol','t1','internal','carol','Carol',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-dave','t1','internal','dave','Dave',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-erin','t1','internal','erin','Erin',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('acct-orgmember-a483','t1','external','orgmember-a483','组织成员账号',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('acct-teamadmin-a483','t1','external','teamadmin-a483','团队管理员账号',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('acct-intmember-a483','t1','external','intmember-a483','内部成员账号',1,'active');
            INSERT INTO organization_memberships VALUES ('u-alice','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-bob','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-carol','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-dave','org-b','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-erin','org-b','org_member',1);
            INSERT INTO organization_memberships VALUES ('acct-orgadmin-a483','org-a','org_admin',1);
            INSERT INTO organization_memberships VALUES ('acct-orgadmin-b483','org-b','org_admin',1);
            INSERT INTO organization_memberships VALUES ('acct-orgmember-a483','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('acct-teamadmin-a483','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('acct-intmember-a483','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('acct-stale483','org-a','org_admin',0);
            INSERT INTO teams VALUES ('tm-a1','t1','org-a','团队 A1','team-a1','研发一组',1);
            INSERT INTO teams VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,0);
            INSERT INTO teams VALUES ('tm-b1','t1','org-b','团队 B1',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-b2','t1','org-b','团队 B2',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-c1','t1','org-c','团队 C1',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-free','t1',NULL,'独立团队',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-ghost-org','t1','org-ghost','缺组织团队',NULL,NULL,1);
            INSERT INTO team_memberships VALUES ('tm-a1','u-alice','admin',1);
            INSERT INTO team_memberships VALUES ('tm-a1','u-bob','user',1);
            INSERT INTO team_memberships VALUES ('tm-a1','u-carol','user',0);
            INSERT INTO team_memberships VALUES ('tm-a1','u-dave','user',1);
            INSERT INTO team_memberships VALUES ('tm-a1','acct-orgmember-a483','user',1);
            INSERT INTO team_memberships VALUES ('tm-a1','acct-teamadmin-a483','admin',1);
            INSERT INTO team_memberships VALUES ('tm-a1','acct-intmember-a483','user',1);
            INSERT INTO team_memberships VALUES ('tm-a2','u-alice','user',1);
            INSERT INTO team_memberships VALUES ('tm-b1','u-dave','user',1);
            INSERT INTO team_memberships VALUES ('tm-b1','u-erin','user',1);
            INSERT INTO team_memberships VALUES ('tm-b2','u-bob','admin',1);
            INSERT INTO team_memberships VALUES ('tm-c1','u-alice','user',1);
            INSERT INTO team_memberships VALUES ('tm-free','u-alice','admin',1);
            INSERT INTO team_memberships VALUES ('tm-free','u-dave','user',1);
            INSERT INTO team_memberships VALUES ('tm-ghost-org','u-alice','user',1);
            INSERT INTO projects VALUES ('p-a1-on','t1','tm-a1',NULL,'项目 A1 启用',NULL,1);
            INSERT INTO projects VALUES ('p-a1-off','t1','tm-a1',NULL,'项目 A1 停用',NULL,0);
            INSERT INTO projects VALUES ('p-a2-on','t1','tm-a2',NULL,'项目 A2',NULL,1);
            INSERT INTO projects VALUES ('p-b1-on','t1','tm-b1',NULL,'项目 B1',NULL,1);
            INSERT INTO projects VALUES ('p-b2-on','t1','tm-b2',NULL,'项目 B2',NULL,1);
            INSERT INTO projects VALUES ('p-c1-on','t1','tm-c1',NULL,'项目 C1',NULL,1);
            INSERT INTO projects VALUES ('p-free-on','t1','tm-free',NULL,'独立项目',NULL,1);
            """
        )
        keys = [
            ("k-a1-on", "u-alice", "org-a", "tm-a1", "p-a1-on", 1, 0),
            ("k-a1-offproj", "u-alice", "org-a", "tm-a1", "p-a1-off", 1, 0),
            ("k-a1-disabled", "u-bob", "org-a", "tm-a1", "p-a1-on", 0, 0),
            ("k-a1-team", None, "org-a", "tm-a1", None, 1, 1),
            ("k-a2-on", "u-alice", "org-a", "tm-a2", "p-a2-on", 1, 0),
            ("k-a2-off", "u-alice", "org-a", "tm-a2", "p-a2-on", 0, 0),
            ("k-b1-on", "u-dave", "org-b", "tm-b1", "p-b1-on", 1, 0),
            ("k-b1-team", None, "org-b", "tm-b1", None, 0, 1),
            ("k-b2-on", "u-bob", "org-b", "tm-b2", "p-b2-on", 1, 0),
            ("k-c1-on", "u-alice", "org-c", "tm-c1", "p-c1-on", 1, 0),
            ("k-free-on", "u-dave", None, "tm-free", "p-free-on", 1, 0),
        ]
        for kid, user_id, org_id, team_id, project_id, enabled, sa in keys:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, "
                "user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (kid, "t1", HASH_SENTINEL + "-" + kid, enabled, PREFIX_SENTINEL + "-" + kid,
                 user_id, org_id, team_id, project_id, None, sa),
            )
    else:
        conn.executescript(
            """
            INSERT INTO organizations VALUES ('org-old','t1','internal',1);
            INSERT INTO teams VALUES ('tm-old','t1','org-old','旧库团队',NULL,NULL,1);
            INSERT INTO team_memberships VALUES ('tm-old','u-old','user',1);
            INSERT INTO projects VALUES ('p-old','t1','tm-old',NULL,'旧库项目',NULL,1);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, project_id)
                VALUES ('k-old','t1','SENTINEL-HASH-OLD','agw-old', 'SENTINEL-PREFIX-OLD','u-old','org-old','tm-old','p-old');
            """
        )
    conn.commit()
    conn.close()


def _create_usage_db(path: Path, *, with_daily: bool = True) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
        """
    )
    if with_daily:
        conn.executescript(
            """
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT,
                user_id TEXT NOT NULL DEFAULT '', team_id TEXT NOT NULL DEFAULT '',
                agent_id TEXT NOT NULL DEFAULT ''
            );
            """
        )
    conn.commit()
    conn.close()


def _create_registry_db(path: Path, *, with_quota_table: bool = True) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO settings VALUES ('usage.day_offset', '+00:00');
        CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER);
        INSERT INTO providers VALUES ('p-483', 'Provider 483', 1);
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
            enabled INTEGER
        );
        INSERT INTO endpoints VALUES ('e-483', 'p-483', 'm-alpha', 'openai_chat', 1);
        CREATE TABLE admin_changes (
            change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT,
            source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT,
            scope TEXT, detail TEXT, changes_json TEXT
        );
        INSERT INTO admin_changes VALUES ('c-team-483', '', '2026-01-01T00:00:00Z', 'root', '',
            '建团队', '[{"op":"team.upsert","id":"tm-a1"}]', 'applied', 'permission', 'org-a', '', '[]');
        """
    )
    if with_quota_table:
        conn.executescript(
            """
            CREATE TABLE quota_policies (
                scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month',
                max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER,
                rpm INTEGER, tpm INTEGER, concurrency INTEGER,
                limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert',
                reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id)
            );
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests)
                VALUES ('team_member','tm-a1:u-alice','month',1000000,1000000,100);
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests)
                VALUES ('team_member','tm-a1:u-bob','month',100000,100000,1);
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests)
                VALUES ('team_member','tm-a1:u-carol','day',-1,NULL,NULL);
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests)
                VALUES ('team_member','tm-a2:u-alice','month',999999999,999999,999);
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests)
                VALUES ('team_member','tm-b1:u-erin','total',NULL,500,10);
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests)
                VALUES ('team_member','tm-missing:u-ghost','month',1000000,NULL,NULL);
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests)
                VALUES ('team','tm-a1','month',NULL,NULL,50);
            """
        )
    conn.commit()
    conn.close()


def _create_admin_pricing(admin_db: Path, now: datetime) -> None:
    """在管理库既有 model_prices 表写一条相对当前时刻已生效的 m-alpha 价格。"""
    effective_from = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    created_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(admin_db)
    conn.execute(
        "INSERT INTO model_prices (id, version, provider_id, model, native_format, currency, "
        "input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros, "
        "effective_from, effective_to, note, created_at, change_id) "
        "VALUES ('pr-483', 1, 'p-483', 'm-alpha', 'openai_chat', 'USD', ?, ?, 0, NULL, ?, NULL, NULL, ?, 'c-price-483')",
        (INT_UNITS, 2 * INT_UNITS, effective_from, created_at),
    )
    conn.commit()
    conn.close()


class TeamDirectory483Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.admin = self.root / "admin.db"
        self.registry = self.root / "reg.db"
        self.keys = self.root / "keys.db"
        self.usage = self.root / "usage.db"
        self.now = _utc_now()
        self.today = self.now.date().isoformat()

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        _create_usage_db(self.usage)
        _create_keys_db(self.keys)
        _create_registry_db(self.registry)
        _create_admin_pricing(self.admin, self.now)
        self._seed_usage()

        def add_account(login: str, kind: str, role: str | None, account_id: str) -> str:
            account, _ = self.store.create_account(
                login, kind, login, created_by="bootstrap", account_id=account_id, invite=False
            )
            if role:
                self.perm.set_role(account["id"], role, updated_by="test")
            return account["id"]

        self.accounts = {
            "platform_admin": add_account("root483", "internal", "platform_admin", "acct-root483"),
            "ops": add_account("ops483", "internal", "ops", "acct-ops483"),
            "cost_admin": add_account("cost483", "internal", "cost_admin", "acct-cost483"),
            "internal_readonly": add_account("readonly483", "internal", "internal_readonly", "acct-readonly483"),
            "org_admin_a": add_account("orgadmin-a483", "external", "org_admin", "acct-orgadmin-a483"),
            "org_admin_b": add_account("orgadmin-b483", "external", "org_admin", "acct-orgadmin-b483"),
            "org_member_a": add_account("orgmember-a483", "external", "org_member", "acct-orgmember-a483"),
            "team_admin_a": add_account("teamadmin-a483", "external", "org_member", "acct-teamadmin-a483"),
            "internal_member_a": add_account("intmember-a483", "internal", "internal_member", "acct-intmember-a483"),
            "no_bind": add_account("nobind483", "external", "org_admin", "acct-nobind483"),
            "stale_bind": add_account("stale483", "external", "org_admin", "acct-stale483"),
            "no_role": add_account("norole483", "external", None, "acct-norole483"),
        }
        self.ctx = self._ctx(self.accounts["platform_admin"], "root483", "internal")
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

    # ── 夹具与助手 ──────────────────────────────────────────────────────────

    def _seed_usage(self) -> None:
        """按当前 UTC 日期相对生成用量行（不写固定日历日期）。"""
        rows = [
            # 团队 tm-a1 / alice：100k in * $1 + 50k out * $2 = 200,000 micros
            (self.today, "org-a", "internal", "p-a1-on", "", "k-a1-on", "m-alpha", "p-483", "e-483", 200, 10, 0, 0, 100_000, 50_000, 0, 0, self.today + "T00:00:00Z", "u-alice", "tm-a1", ""),
            # 对照：alice 在另一团队 tm-b1 的调用，不得计入 tm-a1 的成员花费
            (self.today, "org-b", "external", "p-b1-on", "", "k-b1-on", "m-alpha", "p-483", "e-483", 200, 3, 0, 0, 900_000, 0, 0, 0, self.today + "T00:00:00Z", "u-alice", "tm-b1", ""),
            # 团队 tm-a1 / bob：500k in = 500,000 micros
            (self.today, "org-a", "internal", "p-a1-on", "", "k-a1-disabled", "m-alpha", "p-483", "e-483", 200, 5, 0, 0, 500_000, 0, 0, 0, self.today + "T00:00:00Z", "u-bob", "tm-a1", ""),
            # 团队 tm-a1 / carol：10k in = 10,000 micros
            (self.today, "org-a", "internal", "p-a1-on", "", "k-a1-offproj", "m-alpha", "p-483", "e-483", 200, 2, 0, 0, 10_000, 0, 0, 0, self.today + "T00:00:00Z", "u-carol", "tm-a1", ""),
            # 团队 tm-a1 / dave：100k 计价 + 7k 未计价
            (self.today, "org-a", "internal", "p-a1-on", "", "k-a1-on", "m-alpha", "p-483", "e-483", 200, 1, 0, 0, 100_000, 0, 0, 0, self.today + "T00:00:00Z", "u-dave", "tm-a1", ""),
            (self.today, "org-a", "internal", "p-a1-on", "", "k-a1-on", "m-unpriced", "p-483", "e-483", 200, 1, 0, 0, 4_000, 3_000, 0, 0, self.today + "T00:00:00Z", "u-dave", "tm-a1", ""),
            # 团队 tm-b1 / erin：100 tokens = 100 micros
            (self.today, "org-b", "external", "p-b1-on", "", "k-b1-on", "m-alpha", "p-483", "e-483", 200, 1, 0, 0, 100, 0, 0, 0, self.today + "T00:00:00Z", "u-erin", "tm-b1", ""),
        ]
        conn = sqlite3.connect(self.usage)
        conn.executemany(
            "INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, "
            "model, provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, "
            "cached_tokens, not_captured, last_ts, user_id, team_id, agent_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def _role_of(self, account_id: str | None) -> str | None:
        if not account_id:
            return None
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine", "internal_member"):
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
            "session_id": "sess-483-" + login,
        }

    def _use(self, name: str, kind: str = "external") -> dict:
        account_id = self.accounts[name]
        self.ctx = self._ctx(account_id, name, kind)
        return self.ctx

    def _use_root(self) -> dict:
        return self._use("platform_admin", "internal")

    async def _get_json(self, path: str) -> tuple[int, dict]:
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
        return response.status_code, response.json()

    def _keys_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(sql, params)
        conn.commit()
        conn.close()

    def _assert_no_secrets(self, payload) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        for sentinel in (HASH_SENTINEL, PREFIX_SENTINEL, PLAIN_SENTINEL):
            self.assertNotIn(sentinel, text, "团队读取面不得返回密钥哈希、前缀或明文哨兵")
        self.assertNotIn("key_hash", text, "团队读取面不得返回密钥哈希字段")

    def _list_teams(self, args: dict, role: str = "platform_admin", ctx: dict | None = None) -> dict:
        return chat_tools.dispatch("list_teams", args, role=role, ctx=ctx)

    def _team_detail(self, team_id: str, role: str = "platform_admin", ctx: dict | None = None) -> dict:
        return chat_tools.dispatch("team_detail", {"team_id": team_id}, role=role, ctx=ctx)

    # ── AC-1：目录筛选、字段、可读组织名与页面/对话一致 ──────────────────────

    async def test_ac1_page_teams_filters_member_org_q_combined_clear_and_unknown(self):
        self._use_root()
        _, all_body = await self._get_json("/api/teams")
        self.assertEqual({row["id"] for row in all_body["teams"]}, ALL_TEAMS)

        _, by_org = await self._get_json("/api/teams?org=org-a")
        self.assertEqual({row["id"] for row in by_org["teams"]}, ORG_A_TEAMS)

        # 成员筛选：任意成员关系行（含停用关系）命中；只属于某些团队的用户只返回其团队。
        _, by_alice = await self._get_json("/api/teams?member=u-alice")
        self.assertEqual(
            {row["id"] for row in by_alice["teams"]},
            {"tm-a1", "tm-a2", "tm-c1", "tm-free", "tm-ghost-org"},
        )
        _, by_carol = await self._get_json("/api/teams?member=u-carol")
        self.assertEqual([row["id"] for row in by_carol["teams"]], ["tm-a1"], "停用成员关系也命中")
        _, by_erin = await self._get_json("/api/teams?member=u-erin")
        self.assertEqual([row["id"] for row in by_erin["teams"]], ["tm-b1"])
        _, unknown = await self._get_json("/api/teams?member=u-nobody-483")
        self.assertEqual(unknown["teams"], [], "未知成员编号返回空列表且不报错")

        # 空串忽略；组合条件同时满足；清空恢复全量。
        _, blank_member = await self._get_json("/api/teams?member=")
        self.assertEqual({row["id"] for row in blank_member["teams"]}, ALL_TEAMS)
        _, combo_org_member = await self._get_json("/api/teams?org=org-a&member=u-bob")
        self.assertEqual([row["id"] for row in combo_org_member["teams"]], ["tm-a1"])
        _, combo_q = await self._get_json("/api/teams?q=独立")
        self.assertEqual([row["id"] for row in combo_q["teams"]], ["tm-free"])
        _, combo_all = await self._get_json("/api/teams?org=org-a&member=u-alice&q=A2")
        self.assertEqual([row["id"] for row in combo_all["teams"]], ["tm-a2"])
        _, combo_none = await self._get_json("/api/teams?member=u-bob&q=A2")
        self.assertEqual(combo_none["teams"], [], "组合无匹配返回空列表")
        _, cleared = await self._get_json("/api/teams")
        self.assertEqual({row["id"] for row in cleared["teams"]}, ALL_TEAMS, "清空筛选恢复可见范围全量")

        # 旧库 q 仍按编号/名称/别名匹配。
        _, by_q_id = await self._get_json("/api/teams?q=tm-b")
        self.assertEqual({row["id"] for row in by_q_id["teams"]}, ORG_B_TEAMS)
        _, by_q_alias = await self._get_json("/api/teams?q=team-a1")
        self.assertEqual([row["id"] for row in by_q_alias["teams"]], ["tm-a1"])

    async def test_ac1_page_teams_rows_readable_org_name_counts_status_and_detail_and_chat_parity(self):
        self._use_root()
        _, body = await self._get_json("/api/teams")
        rows = {row["id"]: row for row in body["teams"]}
        for team_id, row in rows.items():
            self.assertTrue(TEAM_LIST_FIELDS.issubset(set(row)), (team_id, sorted(row)))
            self.assertIsInstance(row["enabled"], bool)

        self.assertEqual(rows["tm-a1"]["organization_name"], "研发部")
        self.assertEqual(rows["tm-b1"]["organization_name"], "合作方")
        self.assertIsNone(rows["tm-c1"]["organization_name"], "组织名称为空时返回 null 由调用方回落编号")
        self.assertIsNone(rows["tm-free"]["organization_name"])
        self.assertIsNone(rows["tm-ghost-org"]["organization_name"], "组织不存在返回 null")

        expected = {
            "tm-a1": (7, 2, 4, True),
            "tm-a2": (1, 1, 2, False),
            "tm-b1": (2, 1, 2, True),
            "tm-b2": (1, 1, 1, True),
            "tm-c1": (1, 1, 1, True),
            "tm-free": (2, 1, 1, True),
            "tm-ghost-org": (1, 0, 0, True),
        }
        for team_id, (members, projects, keys, enabled) in expected.items():
            row = rows[team_id]
            self.assertEqual(
                (row["member_count"], row["project_count"], row["key_count"], row["enabled"]),
                (members, projects, keys, enabled),
                team_id,
            )
            detail = await self._get_json(f"/api/teams/{team_id}")
            detail_body = detail[1]
            self.assertEqual(row["member_count"], len(detail_body["members"]), team_id)
            self.assertEqual(row["project_count"], len(detail_body["projects"]), team_id)
            self.assertEqual(row["key_count"], len(detail_body["keys"]), team_id)
            self.assertEqual(detail_body["team"]["organization_name"], row["organization_name"], team_id)
        self._assert_no_secrets(body)

        # 对话 list_teams 同条件同结果集同数值。
        for query, args in (
            ("", {}),
            ("?org=org-a", {"org": "org-a"}),
            ("?member=u-alice", {"member": "u-alice"}),
            ("?member=u-carol", {"member": "u-carol"}),
            ("?member=u-nobody-483", {"member": "u-nobody-483"}),
            ("?q=team-a1", {"q": "team-a1"}),
            ("?org=org-a&member=u-bob", {"org": "org-a", "member": "u-bob"}),
            ("?org=org-a&member=u-alice&q=A2", {"org": "org-a", "member": "u-alice", "q": "A2"}),
        ):
            _, page = await self._get_json("/api/teams" + query)
            chat = self._list_teams(args, ctx=self.ctx)
            self.assertTrue(chat.get("ok"), chat)
            self.assertEqual(chat["total"], len(chat["teams"]))
            page_rows = {row["id"]: row for row in page["teams"]}
            chat_rows = {row["id"]: row for row in chat["teams"]}
            self.assertEqual(set(page_rows), set(chat_rows), query)
            for team_id in page_rows:
                for field in ("organization_id", "organization_name", "name", "team_alias",
                              "description", "enabled", "member_count", "project_count", "key_count"):
                    self.assertEqual(page_rows[team_id][field], chat_rows[team_id][field],
                                     (query, team_id, field))
            self._assert_no_secrets(chat)

    async def test_ac1_chat_list_teams_context_filters_fields_counts_and_a2ui_org_name(self):
        self._use_root()
        result = self._list_teams({}, ctx=self.ctx)
        self.assertTrue(result.get("ok"), result)
        rows = {row["id"]: row for row in result["teams"]}
        self.assertEqual(set(rows), ALL_TEAMS)
        for team_id, row in rows.items():
            self.assertTrue(TEAM_LIST_FIELDS.issubset(set(row)), (team_id, sorted(row)))
        self.assertEqual(rows["tm-a1"]["organization_name"], "研发部")
        self.assertIsNone(rows["tm-c1"]["organization_name"])
        self.assertEqual(
            (rows["tm-a1"]["member_count"], rows["tm-a1"]["project_count"], rows["tm-a1"]["key_count"]),
            (7, 2, 4),
        )

        # A2UI 组织列显示可读名称，缺名/缺组织回落编号，独立团队文案。
        blocks, _diag = chat_a2ui.blocks_for_tool("list_teams", result, "p483")
        table = next((block for block in blocks if block.get("component") == "Table"), None)
        self.assertIsNotNone(table, "A2UI list_teams 需输出团队表格")
        org_index = table["columns"].index("组织")
        by_team = {row[0]: row for row in table["rows"]}
        self.assertEqual(by_team["tm-a1"][org_index], "研发部")
        self.assertEqual(by_team["tm-c1"][org_index], "org-c", "组织名称为空回落组织编号")
        self.assertEqual(by_team["tm-ghost-org"][org_index], "org-ghost", "组织不存在回落组织编号")
        self.assertEqual(by_team["tm-free"][org_index], "独立团队")
        self._assert_no_secrets(blocks)

    async def test_ac1_old_keys_db_missing_org_name_column_falls_back_without_error(self):
        old_keys = self.root / "old-keys.db"
        _create_keys_db(old_keys, with_org_name=False)
        with mock.patch.object(main, "KEYS_DB", str(old_keys)):
            self._use_root()
            _, body = await self._get_json("/api/teams")
            self.assertEqual([row["id"] for row in body["teams"]], ["tm-old"])
            team = body["teams"][0]
            self.assertIn("organization_name", team, "旧库缺 organizations.name 仍返回 organization_name 字段")
            self.assertIsNone(team["organization_name"])
            self.assertEqual((team["member_count"], team["project_count"], team["key_count"]), (1, 1, 1))

            _, detail = await self._get_json("/api/teams/tm-old")
            self.assertIn("organization_name", detail["team"])
            self.assertIsNone(detail["team"]["organization_name"])

            chat = self._list_teams({}, ctx=self.ctx)
            self.assertTrue(chat.get("ok"), chat)
            self.assertEqual(chat["teams"][0]["id"], "tm-old")
            self.assertIn("organization_name", chat["teams"][0])
            blocks, _ = chat_a2ui.blocks_for_tool("list_teams", chat, "p-old")
            table = next(block for block in blocks if block.get("component") == "Table")
            org_index = table["columns"].index("组织")
            self.assertEqual(table["rows"][0][org_index], "org-old", "缺组织名列回落组织编号")

            detail_chat = self._team_detail("tm-old", ctx=self.ctx)
            self.assertTrue(detail_chat.get("ok"), detail_chat)
            self.assertIn("organization_name", detail_chat["team"])
            self.assertIsNone(detail_chat["team"]["organization_name"])
            self._assert_no_secrets([body, detail, chat, detail_chat])

    async def test_ac1_restricted_role_counts_match_detail_lists_and_error_is_readable(self):
        # 绑定角色计数按可见清单同源计算，与详情清单条数一致。
        cases = [
            ("org_admin_a", {"tm-a1": (2, 4), "tm-a2": (0, 2)}, ORG_A_TEAMS),
            ("org_member_a", {"tm-a1": (2, 2), "tm-a2": (0, 0)}, ORG_A_TEAMS),
            ("team_admin_a", {"tm-a1": (2, 4), "tm-a2": (0, 0)}, ORG_A_TEAMS),
            ("internal_member_a", {"tm-a1": (2, 2), "tm-a2": (0, 0)}, ORG_A_TEAMS),
            ("org_admin_b", {"tm-b1": (1, 2), "tm-b2": (1, 1)}, ORG_B_TEAMS),
        ]
        for account, counts, visible_teams in cases:
            with self.subTest(account=account):
                self._use(account)
                _, body = await self._get_json("/api/teams")
                rows = {row["id"]: row for row in body["teams"]}
                self.assertEqual(set(rows), visible_teams, account)
                for team_id, (projects, keys) in counts.items():
                    row = rows[team_id]
                    _, detail = await self._get_json(f"/api/teams/{team_id}")
                    self.assertEqual(row["project_count"], len(detail["projects"]), (account, team_id))
                    self.assertEqual(row["key_count"], len(detail["keys"]), (account, team_id))
                    self.assertEqual(row["member_count"], len(detail["members"]), (account, team_id))
                    self.assertEqual(row["project_count"], projects, (account, team_id))
                    self.assertEqual(row["key_count"], keys, (account, team_id))
                    self._assert_no_secrets(detail)

        # 身份库不可读时返回可读错误码，页面据此显示错误态而不是空列表。
        broken = self.root / "broken-keys.db"
        broken.write_text("not a sqlite database", encoding="utf-8")
        with mock.patch.object(main, "KEYS_DB", str(broken)):
            self._use_root()
            response = await self.client.get("/api/teams")
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json().get("error"), "keys_unreadable")
            self.assertNotIn("teams", response.json())

    # ── AC-2：成员花费与预算余量、三处对照与状态 ─────────────────────────────

    async def test_ac2_member_spend_budget_three_places_match_quotas_and_period_follows_budget(self):
        self._use_root()
        _, detail = await self._get_json("/api/teams/tm-a1")
        _, quotas = await self._get_json("/api/quotas")
        quotas_by_scope = {
            (policy["scope_kind"], policy["scope_id"]): policy for policy in quotas["policies"]
        }
        members = {row["user_id"]: row for row in detail["members"]}
        for user_id, row in members.items():
            self.assertTrue(MEMBER_FIELDS.issubset(set(row)), (user_id, sorted(row)))
            self.assertIsInstance(row["enabled"], bool)

        expected_spend = {
            "u-alice": (200_000, "month", 0, (10, 140_000)),
            "u-bob": (500_000, "month", 0, (5, 500_000)),
            "u-carol": (10_000, "day", 0, (2, 10_000)),
            "u-dave": (100_000, "month", 7_000, (2, 107_000)),
        }
        for user_id, (spend, period, unpriced, _usage) in expected_spend.items():
            row = members[user_id]
            self.assertEqual(row["spend_micros"], spend, user_id)
            self.assertEqual(row["spend_period"], period, user_id)
            self.assertEqual(row["unpriced_tokens"], unpriced, user_id)
            self.assertNotEqual(row["spend_state"], "unavailable", user_id)

        # 未配置预算：不返回 0 预算（null/空），花费仍显示，周期默认 month。
        dave = members["u-dave"]
        self.assertEqual(dave["budget_state"], "unconfigured")
        self.assertFalse(dave["budget"], "未配置预算的 budget 不应伪造为 0 值策略")

        # 已配置成员：团队详情、对话 team_detail 与 /api/quotas（用户详情成员预算卡数据源）三处一致。
        chat_detail = self._team_detail("tm-a1", ctx=self.ctx)
        self.assertTrue(chat_detail.get("ok"), chat_detail)
        chat_members = {row["user_id"]: row for row in chat_detail["members"]}
        for user_id in ("u-alice", "u-bob", "u-carol"):
            page_row = members[user_id]
            chat_row = chat_members[user_id]
            policy = quotas_by_scope[("team_member", f"tm-a1:{user_id}")]
            for field in ("spend_micros", "spend_period", "spend_state", "unpriced_tokens", "budget_state"):
                self.assertEqual(page_row[field], chat_row[field], (user_id, field))
            self.assertNotIn(page_row["budget_state"], ("unconfigured", "unavailable"), user_id)
            self.assertTrue(BUDGET_FIELDS.issubset(set(page_row["budget"])), (user_id, sorted(page_row["budget"])))
            self.assertEqual(page_row["budget"], chat_row["budget"], user_id)
            for field in BUDGET_FIELDS:
                self.assertEqual(page_row["budget"].get(field), policy.get(field), (user_id, field))
            self.assertEqual(page_row["spend_micros"], policy["usage"]["spent_micros"], user_id)
            self.assertEqual(page_row["unpriced_tokens"], policy["usage"]["unpriced_tokens"], user_id)
            self.assertEqual(page_row["spend_period"], policy["period"], user_id)

        # 同成员在另一团队（tm-a2）的预算不串到 tm-a1，也不被 tm-a1 的预算串入。
        alice = members["u-alice"]
        self.assertEqual(alice["budget"]["max_requests"], 100)
        self.assertEqual(alice["budget"]["max_amount_micros"], 1_000_000)
        self.assertEqual(alice["budget"]["remaining"]["requests"], 90)
        self.assertEqual(alice["budget"]["remaining"]["tokens"], 850_000)
        self.assertEqual(alice["budget"]["remaining"]["spent_micros"], 800_000)
        self.assertEqual(alice["budget"]["over_by"], {"requests": 0, "tokens": 0, "spent_micros": 0})
        self.assertEqual(alice["budget"]["used_percent"], 20.0)

        bob = members["u-bob"]
        self.assertEqual(bob["budget"]["remaining"], {"requests": -4, "tokens": -400_000, "spent_micros": -400_000})
        self.assertEqual(bob["budget"]["over_by"], {"requests": 4, "tokens": 400_000, "spent_micros": 400_000})
        self.assertEqual(bob["budget"]["used_percent"], 500.0)

        carol = members["u-carol"]
        self.assertEqual(carol["budget"]["period"], "day")
        self.assertEqual(carol["budget"]["max_amount_micros"], -1)
        self.assertEqual(carol["budget"]["remaining"], {"requests": None, "tokens": None, "spent_micros": None})
        self.assertIsNone(carol["budget"]["used_percent"], "不限上限不计百分比")

        # 角色与启用状态保留（含停用成员关系）。
        self.assertEqual(members["u-alice"]["role"], "admin")
        self.assertTrue(members["u-alice"]["enabled"])
        self.assertEqual(members["u-bob"]["role"], "user")
        self.assertTrue(members["u-bob"]["enabled"])
        self.assertFalse(members["u-carol"]["enabled"], "停用成员关系如实展示")

    async def test_ac2_member_spend_only_counts_own_team_and_user_with_unpriced_tokens(self):
        self._use_root()
        _, detail = await self._get_json("/api/teams/tm-a1")
        members = {row["user_id"]: row for row in detail["members"]}
        # alice 在 tm-b1 还有 900,000 micros 的对照调用，不得计入 tm-a1。
        self.assertEqual(members["u-alice"]["spend_micros"], 200_000)
        # 同队 bob 的调用不串给 alice 或 dave。
        self.assertEqual(members["u-bob"]["spend_micros"], 500_000)
        self.assertEqual(members["u-dave"]["spend_micros"], 100_000)
        # 未计价令牌单列，且不影响已计价花费。
        self.assertEqual(members["u-dave"]["unpriced_tokens"], 7_000)
        self.assertEqual(members["u-alice"]["unpriced_tokens"], 0)

        # 另一团队 tm-b1 的 erin 花费只算 tm-b1（今日 100 tokens = 100 micros），预算周期 total 跟随预算。
        _, detail_b = await self._get_json("/api/teams/tm-b1")
        erin = {row["user_id"]: row for row in detail_b["members"]}["u-erin"]
        self.assertEqual(erin["spend_micros"], 100)
        self.assertEqual(erin["spend_period"], "total")
        self.assertEqual(erin["unpriced_tokens"], 0)
        self.assertEqual(erin["budget"]["max_tokens"], 500)
        self.assertIsNone(erin["budget"]["max_amount_micros"], "金额留空为继承")
        self.assertEqual(erin["budget"]["remaining"], {"requests": 9, "tokens": 400, "spent_micros": None})
        self.assertEqual(erin["budget"]["used_percent"], 20.0)

    async def test_ac2_unconfigured_budget_and_unavailable_usage_or_registry_states(self):
        # 1）用量库不可用（未配置/文件不存在）：花费不可计算；已配置预算保留上限。
        with mock.patch.object(main, "USAGE_DB", str(self.root / "missing-usage.db")):
            self._use_root()
            _, detail = await self._get_json("/api/teams/tm-a1")
            members = {row["user_id"]: row for row in detail["members"]}
            self.assertEqual(members["u-alice"]["spend_state"], "unavailable")
            self.assertEqual(members["u-dave"]["spend_state"], "unavailable")
            self.assertNotIn(members["u-alice"]["budget_state"], ("unconfigured", "unavailable"))
            self.assertEqual(members["u-alice"]["budget"]["max_amount_micros"], 1_000_000, "保留上限")
            self.assertEqual(members["u-alice"]["budget"]["max_requests"], 100)
            self.assertEqual(members["u-dave"]["budget_state"], "unconfigured")
            chat = self._team_detail("tm-a1", ctx=self.ctx)
            self.assertTrue(chat.get("ok"), chat)
            blocks, _ = chat_a2ui.blocks_for_tool("team_detail", chat, "p483")
            text = json.dumps(blocks, ensure_ascii=False)
            self.assertIn("花费暂时无法计算", text)
            self.assertIn("暂时无法计算", text, "已配置但用量不可读时余量与已用显示暂时无法计算")
            self.assertIn("未配置预算", text, "未配置预算仍明确说明")

        # 2）用量库存在但缺 usage_daily 表：同样按 unavailable 处理，不显示为 0。
        no_daily = self.root / "usage-no-daily.db"
        _create_usage_db(no_daily, with_daily=False)
        with mock.patch.object(main, "USAGE_DB", str(no_daily)):
            self._use_root()
            _, detail = await self._get_json("/api/teams/tm-a1")
            members = {row["user_id"]: row for row in detail["members"]}
            self.assertEqual(members["u-alice"]["spend_state"], "unavailable")

        # 3）登记库不可用（未配置/文件不存在）：预算不可读但不误报未配置；花费仍展示。
        with mock.patch.object(main, "REGISTRY_DB", str(self.root / "missing-reg.db")):
            self._use_root()
            _, detail = await self._get_json("/api/teams/tm-a1")
            members = {row["user_id"]: row for row in detail["members"]}
            self.assertEqual(members["u-dave"]["budget_state"], "unavailable")
            self.assertEqual(members["u-alice"]["budget_state"], "unavailable")
            self.assertNotEqual(members["u-alice"]["spend_state"], "unavailable")
            self.assertEqual(members["u-alice"]["spend_micros"], 200_000, "预算读不了不影响花费展示")
            chat = self._team_detail("tm-a1", ctx=self.ctx)
            self.assertTrue(chat.get("ok"), chat)
            blocks, _ = chat_a2ui.blocks_for_tool("team_detail", chat, "p483")
            self.assertIn("预算暂时无法读取", json.dumps(blocks, ensure_ascii=False))

        # 4）登记库存在但缺 quota_policies 表：同样预算不可读，不误报未配置。
        no_quota = self.root / "reg-no-quota.db"
        _create_registry_db(no_quota, with_quota_table=False)
        with mock.patch.object(main, "REGISTRY_DB", str(no_quota)):
            self._use_root()
            _, detail = await self._get_json("/api/teams/tm-a1")
            members = {row["user_id"]: row for row in detail["members"]}
            self.assertEqual(members["u-alice"]["budget_state"], "unavailable")
            self.assertEqual(members["u-dave"]["budget_state"], "unavailable")
            self.assertEqual(members["u-dave"]["spend_micros"], 100_000)

        # 5）正常库下未配置成员（dave）花费仍显示且预算状态明确为未配置。
        self._use_root()
        _, normal = await self._get_json("/api/teams/tm-a1")
        dave = {row["user_id"]: row for row in normal["members"]}["u-dave"]
        self.assertEqual(dave["budget_state"], "unconfigured")
        self.assertEqual(dave["spend_micros"], 100_000)
        self.assertEqual(dave["spend_period"], "month")
        self.assertEqual(dave["spend_state"] != "unavailable", True)

    async def test_ac2_team_detail_no_secrets_and_member_queries_do_not_scale_with_member_count(self):
        # 构造两个只有成员数不同的团队：tm-few（1 人）与 tm-many（8 人），每人一条成员预算。
        def add_team(team_id: str, member_count: int) -> None:
            conn = sqlite3.connect(self.keys)
            try:
                conn.execute(
                    "INSERT INTO teams VALUES (?,?,?,?,?,?,?)",
                    (team_id, "t1", "org-a", "团队 " + team_id, None, None, 1),
                )
                conn.execute(
                    "INSERT INTO projects VALUES (?,?,?,?,?,?,?)",
                    ("p-" + team_id, "t1", team_id, None, "项目 " + team_id, None, 1),
                )
                for index in range(member_count):
                    user_id = f"u-{team_id}-{index}"
                    conn.execute(
                        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES (?,?,?,?,?,?,?)",
                        (user_id, "t1", "internal", user_id, user_id, 1, "active"),
                    )
                    conn.execute(
                        "INSERT INTO team_memberships VALUES (?,?,?,?)",
                        (team_id, user_id, "user", 1),
                    )
                conn.commit()
            finally:
                conn.close()
            reg = sqlite3.connect(self.registry)
            try:
                for index in range(member_count):
                    user_id = f"u-{team_id}-{index}"
                    reg.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests) "
                        "VALUES ('team_member', ?, 'month', 1000000, 100000, 10)",
                        (team_id + ":" + user_id,),
                    )
                reg.commit()
            finally:
                reg.close()

        add_team("tm-few", 1)
        add_team("tm-many", 8)

        async def count_queries(path: str) -> tuple[dict, int, list[str]]:
            sqls: list[str] = []
            real_connect = sqlite3.connect

            def wrapped(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                conn.set_trace_callback(lambda sql: sqls.append(sql))
                return conn

            with mock.patch.object(sqlite3, "connect", side_effect=wrapped):
                response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json(), len(sqls), sqls

        self._use_root()
        few_body, few_total, few_sqls = await count_queries("/api/teams/tm-few")
        many_body, many_total, many_sqls = await count_queries("/api/teams/tm-many")
        self.assertEqual(len(few_body["members"]), 1, few_body)
        self.assertEqual(len(many_body["members"]), 8, many_body)
        self.assertTrue(all(row["budget_state"] not in ("unconfigured", "unavailable") for row in many_body["members"]))
        self.assertTrue(any("usage_daily" in sql.lower() for sql in many_sqls), "成员花费需读取用量日汇总")
        self.assertEqual(
            many_total, few_total,
            "团队详情查询次数不得随成员数线性增长（无 N+1）；few=%d many=%d" % (few_total, many_total),
        )

        # 对话 team_detail 与页面共用同一批量读取策略。
        chat_sqls: list[str] = []
        real_connect = sqlite3.connect

        def wrapped_chat(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(lambda sql: chat_sqls.append(sql))
            return conn

        with mock.patch.object(sqlite3, "connect", side_effect=wrapped_chat):
            chat_many = self._team_detail("tm-many", ctx=self.ctx)
        self.assertTrue(chat_many.get("ok"), chat_many)
        self.assertEqual(len(chat_many["members"]), 8)
        self.assertGreater(len(chat_sqls), 0)
        # 对比 1 人团队：查询次数应一致。
        chat_few_sqls: list[str] = []

        def wrapped_chat_few(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(lambda sql: chat_few_sqls.append(sql))
            return conn

        with mock.patch.object(sqlite3, "connect", side_effect=wrapped_chat_few):
            chat_few = self._team_detail("tm-few", ctx=self.ctx)
        self.assertTrue(chat_few.get("ok"), chat_few)
        self.assertEqual(len(chat_sqls), len(chat_few_sqls), "对话 team_detail 同样不得逐成员查询")

        # 详情与内嵌概览无敏感凭据。
        detail = (await self._get_json("/api/teams/tm-a1"))[1]
        self._assert_no_secrets(detail)
        self._assert_no_secrets(chat_many)

    # ── AC-3：分角色可见范围、内嵌裁剪与失败关闭 ─────────────────────────────

    async def test_ac3_role_visibility_team_scope_and_uniform_not_found(self):
        # 内部固定四角色全量。
        for role_name in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            with self.subTest(role=role_name):
                self._use(role_name, "internal")
                _, body = await self._get_json("/api/teams")
                rows = {row["id"]: row for row in body["teams"]}
                self.assertEqual(set(rows), ALL_TEAMS, role_name)
                for team_id in rows:
                    self.assertIn("organization_name", rows[team_id], "目录行含可读组织名字段")
                _, detail_b = await self._get_json("/api/teams/tm-b1")
                self.assertEqual(detail_b["team"]["id"], "tm-b1")
                _, detail_free = await self._get_json("/api/teams/tm-free")
                self.assertEqual(detail_free["team"]["id"], "tm-free")
                chat = self._list_teams({}, ctx=self.ctx)
                self.assertTrue(chat.get("ok"), chat)
                self.assertEqual({row["id"] for row in chat["teams"]}, ALL_TEAMS)

        # 绑定角色：只看到绑定组织内的团队（团队管理员不另收窄）；跨组织与不存在同样 404 响应。
        for role_name, expected, foreign_team in (
            ("org_admin_a", ORG_A_TEAMS, "tm-b1"),
            ("org_member_a", ORG_A_TEAMS, "tm-b1"),
            ("team_admin_a", ORG_A_TEAMS, "tm-b1"),
            ("internal_member_a", ORG_A_TEAMS, "tm-b1"),
            ("org_admin_b", ORG_B_TEAMS, "tm-a1"),
        ):
            with self.subTest(role=role_name):
                self._use(role_name)
                _, body = await self._get_json("/api/teams")
                self.assertEqual({row["id"] for row in body["teams"]}, expected, role_name)
                chat = self._list_teams({}, role="org_admin" if role_name == "org_admin_a" else "org_member", ctx=self.ctx)
                self.assertTrue(chat.get("ok"), chat)
                self.assertEqual({row["id"] for row in chat["teams"]}, expected, "对话与页面同可见团队")

                cross = await self.client.get(f"/api/teams/{foreign_team}")
                ghost = await self.client.get("/api/teams/team-nope-483")
                missing_org_team = await self.client.get("/api/teams/tm-ghost-org")
                for resp in (cross, ghost, missing_org_team):
                    self.assertEqual(resp.status_code, 404, resp.text)
                    self.assertEqual(resp.json().get("error"), "team_not_found")
                self.assertEqual(cross.json(), ghost.json(), "跨组织与不存在团队响应完全一致，不泄露存在性")
                self.assertEqual(cross.json(), missing_org_team.json())
                self.assertNotIn("tm-b1", json.dumps(cross.json(), ensure_ascii=False))

        # 无绑定/失效绑定/未知角色：路由层默认拒绝且无任何团队数据（见下个用例的 zero-data 细分）。
        for role_name in ("no_bind", "stale_bind", "no_role"):
            with self.subTest(role=role_name):
                self._use(role_name)
                resp = await self.client.get("/api/teams")
                self.assertEqual(resp.status_code, 403, resp.text)
                self.assertIn(resp.json().get("reason"), ("no_binding", "no_role"), resp.text)
                detail_resp = await self.client.get("/api/teams/tm-a1")
                self.assertEqual(detail_resp.status_code, 403, detail_resp.text)
                self.assertNotIn("tm-a1", json.dumps(resp.json(), ensure_ascii=False))

    async def test_ac3_embedded_projects_keys_trimmed_to_visible_scope_counts_match_list(self):
        cases = [
            # account, team, expected_projects, expected_keys
            ("org_admin_a", "tm-a1", {"p-a1-on", "p-a1-off"}, {"k-a1-on", "k-a1-offproj", "k-a1-disabled", "k-a1-team"}),
            ("org_admin_a", "tm-a2", set(), {"k-a2-on", "k-a2-off"}),
            ("org_member_a", "tm-a1", {"p-a1-on", "p-a1-off"}, {"k-a1-on", "k-a1-disabled"}),
            ("org_member_a", "tm-a2", set(), set()),
            ("team_admin_a", "tm-a1", {"p-a1-on", "p-a1-off"}, {"k-a1-on", "k-a1-offproj", "k-a1-disabled", "k-a1-team"}),
            ("team_admin_a", "tm-a2", set(), set()),
            ("internal_member_a", "tm-a1", {"p-a1-on", "p-a1-off"}, {"k-a1-on", "k-a1-disabled"}),
            ("org_admin_b", "tm-b1", {"p-b1-on"}, {"k-b1-on", "k-b1-team"}),
        ]
        for account, team_id, projects, keys in cases:
            with self.subTest(account=account, team=team_id):
                self._use(account)
                _, detail = await self._get_json(f"/api/teams/{team_id}")
                detail_projects = {row["id"] for row in detail["projects"]}
                detail_keys = {row["id"] for row in detail["keys"]}
                self.assertEqual(detail_projects, projects, (account, team_id))
                self.assertEqual(detail_keys, keys, (account, team_id))
                for key in detail["keys"]:
                    self.assertTrue(set(key) <= KEY_WHITELIST, (account, team_id, sorted(key)))
                    self.assertIsInstance(key["enabled"], bool)
                    self.assertIsInstance(key["is_service_account"], bool)
                # 项目清单与 /api/projects?team= 同源（#143 展示范围助手），不另写第二套。
                _, project_list = await self._get_json(f"/api/projects?team={team_id}")
                self.assertEqual({row["id"] for row in project_list["projects"]}, projects, (account, team_id))
                # 密钥清单与 /api/keys?team= 同源（key_row_visible），且列表计数等于详情条数。
                _, key_list = await self._get_json(f"/api/keys?team={team_id}")
                self.assertEqual({row["id"] for row in key_list["keys"]}, keys, (account, team_id))
                _, team_list = await self._get_json("/api/teams")
                row = next(item for item in team_list["teams"] if item["id"] == team_id)
                self.assertEqual(row["project_count"], len(projects), (account, team_id))
                self.assertEqual(row["key_count"], len(keys), (account, team_id))
                self.assertEqual(row["project_count"], len(detail["projects"]), (account, team_id))
                self.assertEqual(row["key_count"], len(detail["keys"]), (account, team_id))
                hidden = ({"p-a1-off", "p-a2-on", "p-b1-on", "p-b2-on"} - projects) | (
                    {"k-a1-offproj", "k-a1-team", "k-a2-on", "k-a2-off", "k-b1-on", "k-b1-team"} - keys
                )
                text = json.dumps(detail, ensure_ascii=False)
                for item in hidden:
                    self.assertNotIn(item, text, (account, team_id, item))

    async def test_ac3_team_admin_directory_not_narrowed_embedded_trimmed_page_and_chat_same(self):
        self._use("team_admin_a")
        _, body = await self._get_json("/api/teams")
        self.assertEqual({row["id"] for row in body["teams"]}, ORG_A_TEAMS, "团队管理员不另收窄目录")
        _, detail_a1 = await self._get_json("/api/teams/tm-a1")
        _, detail_a2 = await self._get_json("/api/teams/tm-a2")
        self.assertEqual({row["id"] for row in detail_a1["projects"]}, {"p-a1-on", "p-a1-off"})
        self.assertEqual(len(detail_a1["keys"]), 4, "团队管理员可见本管理团队全部密钥（含停用）")
        self.assertEqual(detail_a2["projects"], [])
        self.assertEqual(detail_a2["keys"], [])

        chat_list = self._list_teams({}, role="org_member", ctx=self.ctx)
        self.assertTrue(chat_list.get("ok"), chat_list)
        self.assertEqual({row["id"] for row in chat_list["teams"]}, ORG_A_TEAMS)
        page_row = next(row for row in body["teams"] if row["id"] == "tm-a1")
        chat_row = next(row for row in chat_list["teams"] if row["id"] == "tm-a1")
        self.assertEqual(page_row["key_count"], chat_row["key_count"])
        self.assertEqual(page_row["project_count"], chat_row["project_count"])

        chat_a1 = self._team_detail("tm-a1", role="org_member", ctx=self.ctx)
        self.assertTrue(chat_a1.get("ok"), chat_a1)
        self.assertEqual({row["id"] for row in chat_a1["projects"]}, {"p-a1-on", "p-a1-off"})
        self.assertEqual({row["id"] for row in chat_a1["keys"]}, {row["id"] for row in detail_a1["keys"]})
        self.assertEqual(chat_a1["member_count"], len(detail_a1["members"]))
        self.assertEqual(chat_a1["project_count"], len(detail_a1["projects"]))
        self.assertEqual(chat_a1["key_count"], len(detail_a1["keys"]))
        self.assertEqual(chat_a1["members"], detail_a1["members"], "对话与页面成员花费/预算同口径")
        self._assert_no_secrets(chat_a1)

        chat_a2 = self._team_detail("tm-a2", role="org_member", ctx=self.ctx)
        self.assertTrue(chat_a2.get("ok"), chat_a2)
        self.assertEqual(chat_a2["projects"], [])
        self.assertEqual(chat_a2["keys"], [])
        self.assertEqual(chat_a2["project_count"], 0)
        self.assertEqual(chat_a2["key_count"], 0)

        # 组织成员（非管理员）对话 team_detail 与页面同一裁剪。
        self._use("org_member_a")
        _, page_member = await self._get_json("/api/teams/tm-a1")
        chat_member = self._team_detail("tm-a1", role="org_member", ctx=self.ctx)
        self.assertTrue(chat_member.get("ok"), chat_member)
        self.assertEqual({row["id"] for row in chat_member["projects"]}, {row["id"] for row in page_member["projects"]})
        self.assertEqual({row["id"] for row in chat_member["keys"]}, {row["id"] for row in page_member["keys"]})
        self.assertEqual(chat_member["members"], page_member["members"])

    async def test_ac3_unbound_stale_and_missing_context_fail_closed_zero_data(self):
        # 真实无绑定/失效账号：接口拒绝、零团队数据。
        for name in ("no_bind", "stale_bind", "no_role"):
            with self.subTest(account=name):
                self._use(name)
                for path in ("/api/teams", "/api/teams/tm-a1"):
                    resp = await self.client.get(path)
                    self.assertEqual(resp.status_code, 403, (name, path, resp.text))
                    body = resp.json()
                    self.assertIn(body.get("reason"), ("no_binding", "no_role"), body)
                    text = json.dumps(body, ensure_ascii=False)
                    for marker in ("tm-a1", "tm-a2", "tm-b1", "u-alice", "p-a1-on"):
                        self.assertNotIn(marker, text)

        # 数据范围解析为 invalid（模拟绑定失效/无绑定）：目录空、详情 404、对话失败关闭零数据。
        invalid_scope = {"invalid": True, "reason": "no_binding"}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=invalid_scope):
            self._use_root()
            _, body = await self._get_json("/api/teams")
            self.assertEqual(body["teams"], [])
            detail = await self.client.get("/api/teams/tm-a1")
            self.assertEqual(detail.status_code, 404)
            self.assertEqual(detail.json(), {"error": "team_not_found"})

            chat_list = self._list_teams({}, ctx=self.ctx)
            self.assertFalse(chat_list.get("ok"), chat_list)
            self.assertNotIn("teams", chat_list)
            self.assertTrue(str(chat_list.get("error") or "").strip())
            chat_detail = self._team_detail("tm-a1", ctx=self.ctx)
            self.assertFalse(chat_detail.get("ok"), chat_detail)
            for field in ("team", "members", "projects", "keys", "member_count", "project_count", "key_count"):
                self.assertNotIn(field, chat_detail)
            self.assertTrue(str(chat_detail.get("error") or "").strip())

        # 对话工具缺会话上下文/缺账号/无绑定/失效绑定一律失败关闭零数据。
        self._use_root()
        root_ctx = dict(self.ctx)
        missing_ctx_cases = [
            (None, "platform_admin"),
            ({}, "platform_admin"),
            ({"account_id": ""}, "platform_admin"),
            ({"role": "platform_admin"}, "platform_admin"),
        ]
        for ctx, role in missing_ctx_cases:
            with self.subTest(ctx=ctx):
                for name in ("list_teams", "team_detail"):
                    args = {"team_id": "tm-a1"} if name == "team_detail" else {}
                    result = chat_tools.dispatch(name, args, role=role, ctx=ctx)
                    self.assertFalse(result.get("ok"), (name, ctx, result))
                    self.assertNotIn("teams", result)
                    self.assertNotIn("team", result)
                    self.assertNotIn("members", result)

        for name in ("no_bind", "stale_bind", "no_role"):
            account_ctx = self._ctx(self.accounts[name], name, "external")
            for tool in ("list_teams", "team_detail"):
                args = {"team_id": "tm-a1"} if tool == "team_detail" else {}
                result = chat_tools.dispatch(tool, args, role="org_admin", ctx=account_ctx)
                self.assertFalse(result.get("ok"), (name, tool, result))
                self.assertNotIn("teams", result)
                self.assertNotIn("team", result)
                self.assertTrue(str(result.get("error") or "").strip())
        # 平台超管上下文可正常查询（对照，证明上述失败来自失败关闭而非环境坏）。
        ok_result = self._list_teams({}, ctx=root_ctx)
        self.assertTrue(ok_result.get("ok"), ok_result)

    async def test_ac3_chat_team_detail_scope_trim_cross_org_unified_message_and_a2ui_tables(self):
        self._use_root()
        detail = self._team_detail("tm-a1", ctx=self.ctx)
        self.assertTrue(detail.get("ok"), detail)
        for field in ("team", "members", "projects", "keys", "member_count", "project_count", "key_count"):
            self.assertIn(field, detail)
        self.assertEqual(detail["member_count"], len(detail["members"]))
        self.assertEqual(detail["project_count"], len(detail["projects"]))
        self.assertEqual(detail["key_count"], len(detail["keys"]))
        self.assertEqual(detail["team"]["organization_name"], "研发部")
        for key in detail["keys"]:
            self.assertTrue(set(key) <= KEY_WHITELIST, sorted(key))
        self._assert_no_secrets(detail)

        # A2UI：概览/成员/项目/密钥以表格呈现，空态文案可读。
        blocks, _diag = chat_a2ui.blocks_for_tool("team_detail", detail, "p483")
        tables = [block for block in blocks if block.get("component") == "Table"]
        self.assertGreaterEqual(len(tables), 3, "团队详情 A2UI 需覆盖成员、项目与密钥表格")
        a2ui_text = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("研发部", a2ui_text)
        self.assertIn("u-alice", a2ui_text)
        self.assertIn("未配置预算", a2ui_text, "未配置预算成员在对话中明确说明")
        self.assertIn("未计价", a2ui_text, "未计价令牌提示")
        self.assertIn("p-a1-on", a2ui_text)
        self.assertIn("k-a1-on", a2ui_text)
        self._assert_no_secrets(blocks)

        # 不存在与跨组织统一同一句未找到提示，零数据。
        missing = self._team_detail("team-nope-483", ctx=self.ctx)
        self.assertFalse(missing.get("ok"), missing)
        self.assertEqual(missing.get("error"), "未找到该团队，或当前账号无权查看")
        for field in ("team", "members", "projects", "keys"):
            self.assertNotIn(field, missing)

        self._use("org_admin_a")
        cross = self._team_detail("tm-b1", role="org_admin", ctx=self.ctx)
        ghost = self._team_detail("tm-ghost-org", role="org_admin", ctx=self.ctx)
        missing_bound = self._team_detail("team-nope-483", role="org_admin", ctx=self.ctx)
        self.assertFalse(cross.get("ok"), cross)
        self.assertFalse(ghost.get("ok"), ghost)
        self.assertEqual(cross.get("error"), missing.get("error"), "跨组织与不存在团队同一句未找到")
        self.assertEqual(ghost.get("error"), missing.get("error"))
        self.assertEqual(missing_bound.get("error"), missing.get("error"))
        self.assertNotIn("tm-b1", json.dumps(cross, ensure_ascii=False))
        self.assertNotIn("k-b1", json.dumps(cross, ensure_ascii=False))

    async def test_ac3_chat_info_dynamic_team_detail_under_team_read(self):
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("team_detail"), "team.read", "team_detail 映射到既有 team.read")
        self.assertEqual(perm.tool_action("team_detail"), "team.read")
        for role_name in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            with self.subTest(role=role_name):
                self._use(role_name, "internal")
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 200, info.text)
                tools = info.json()["tools"]
                self.assertIn("team_detail", tools, "team.read 角色下动态包含 team_detail")
                self.assertIn("list_teams", tools)
                self.assertEqual(len(tools), expected_chat_tool_count(role_name), "不写死绝对工具计数")
                self.assertEqual(
                    tools,
                    [item["function"]["name"] for item in chat_routes._tool_schemas(role_name)],
                )
                self.assertEqual(len(tools), len(set(tools)))

        # 绑定角色与机器账号无 chat.use 入口，/api/chat/info 拒绝。
        for role_name in ("org_admin_a", "org_member_a", "team_admin_a", "internal_member_a", "no_bind"):
            with self.subTest(denied=role_name):
                self._use(role_name)
                denied = await self.client.get("/api/chat/info")
                self.assertEqual(denied.status_code, 403, (role_name, denied.text))
                self.assertEqual(denied.json().get("action"), "chat.use")

    async def test_t13_quotas_team_member_filter_bound_org_not_project_narrowed(self):
        # T13（PD 2027-01-02 01:56 裁决 A，评论 8287297167）：team_member 策略按所属团队绑定组织范围裁剪，
        # 不按项目或所在/管理团队二次收紧；跨组织与无法证明归属（团队不存在）一律隐藏。
        org_a_members = {
            "tm-a1:u-alice",
            "tm-a1:u-bob",
            "tm-a1:u-carol",
            "tm-a2:u-alice",
        }
        for name in ("org_admin_a", "org_member_a", "team_admin_a"):
            with self.subTest(account=name):
                self._use(name)
                _, body = await self._get_json("/api/quotas")
                team_member_ids = {
                    policy["scope_id"]
                    for policy in body["policies"]
                    if policy["scope_kind"] == "team_member"
                }
                self.assertEqual(team_member_ids, org_a_members, "绑定组织范围裁剪，不按项目/团队二次收紧")
                alice_policy = next(
                    policy for policy in body["policies"]
                    if policy["scope_kind"] == "team_member" and policy["scope_id"] == "tm-a1:u-alice"
                )
                self.assertEqual(alice_policy["usage"]["spent_micros"], 200_000)
                # 组织成员加入 tm-a1 后仍能看到同组织其他团队成员预算（不按项目/团队二次收紧）。
                bob_policy = next(
                    policy for policy in body["policies"]
                    if policy["scope_kind"] == "team_member" and policy["scope_id"] == "tm-a1:u-bob"
                )
                self.assertEqual(bob_policy["usage"]["spent_micros"], 500_000)
                self.assertNotIn("tm-b1:u-erin", team_member_ids)
                self.assertNotIn("tm-missing:u-ghost", team_member_ids)

        self._use("org_admin_b")
        _, body_b = await self._get_json("/api/quotas")
        team_member_b = {
            policy["scope_id"] for policy in body_b["policies"] if policy["scope_kind"] == "team_member"
        }
        self.assertEqual(team_member_b, {"tm-b1:u-erin"})

        # 无绑定/失效绑定路由层拒绝（失败关闭无策略返回）。
        for name in ("no_bind", "stale_bind", "no_role"):
            with self.subTest(denied=name):
                self._use(name)
                resp = await self.client.get("/api/quotas")
                self.assertEqual(resp.status_code, 403, (name, resp.text))
                self.assertNotIn("policies", resp.json())

        # 无法证明归属（scope invalid）时全部隐藏。
        with mock.patch.object(
            main.bindings_module, "scope_for_ctx", return_value={"invalid": True, "reason": "no_binding"}
        ):
            self._use_root()
            _, body = await self._get_json("/api/quotas")
            self.assertEqual(body["policies"], [])

        # 平台超管（内部角色）看到全部策略；对话 list_quotas 与 /api/quotas 同源。
        self._use_root()
        _, root_body = await self._get_json("/api/quotas")
        root_ids = {(p["scope_kind"], p["scope_id"]) for p in root_body["policies"]}
        self.assertIn(("team_member", "tm-a1:u-alice"), root_ids)
        self.assertIn(("team_member", "tm-b1:u-erin"), root_ids)
        self.assertIn(("team_member", "tm-missing:u-ghost"), root_ids, "不受限角色可见全部策略行")
        chat_quotas = chat_tools.dispatch("list_quotas", {}, ctx=self.ctx)
        self.assertTrue(chat_quotas.get("ok"), chat_quotas)
        chat_ids = {(p["scope_kind"], p["scope_id"]) for p in chat_quotas["policies"]}
        self.assertEqual(chat_ids, root_ids, "list_quotas 与 /api/quotas 同源")

    async def test_ac3_no_sensitive_credentials_across_team_read_surfaces(self):
        self._use_root()
        _, listing = await self._get_json("/api/teams")
        _, detail = await self._get_json("/api/teams/tm-a1")
        chat_list = self._list_teams({}, ctx=self.ctx)
        chat_detail = self._team_detail("tm-a1", ctx=self.ctx)
        self.assertTrue(chat_list.get("ok"), chat_list)
        self.assertTrue(chat_detail.get("ok"), chat_detail)
        blocks_list, _ = chat_a2ui.blocks_for_tool("list_teams", chat_list, "p483")
        blocks_detail, _ = chat_a2ui.blocks_for_tool("team_detail", chat_detail, "p483")
        for payload in (listing, detail, chat_list, chat_detail, blocks_list, blocks_detail):
            self._assert_no_secrets(payload)
        for key in detail["keys"] + chat_detail["keys"]:
            self.assertTrue(set(key) <= KEY_WHITELIST, sorted(key))
            self.assertNotIn("key_hash", key)
            self.assertNotIn("key_prefix", key)
        for member in detail["members"]:
            self.assertNotIn("password", json.dumps(member, ensure_ascii=False).lower())


    async def test_ac3_visible_rows_mask_cross_scope_attribution_identifiers_root_raw(self):
        # 可见行内跨范围归属标识展示口径（COO 2027-01-02 design.md 新规 + PM 要求，设计补充第一至三节）：
        # 受限角色可见行中不展示可见范围外的团队/项目/归属标识（清空为 null），复用 #143
        # key_row_visible / attribution_maps / mask_key_attribution 口径；可见性与计数不变；
        # 平台超管保持原始展示。本用例只在临时库内追加自用密钥夹具，不改既有用例样本：
        # 密钥挂在可见团队 tm-a1 下，但项目/默认归属指向范围外项目（跨组织 p-b1-on 与同组织
        # 停用团队项目 p-a2-on），另加一把纯团队密钥（is_service_account=0）验证用户/项目占位「—」。
        conn = sqlite3.connect(self.keys)
        conn.execute("ALTER TABLE virtual_keys ADD COLUMN default_project_id TEXT")
        extra_keys = [
            ("k-a1-crossproj", "u-bob", "org-a", "tm-a1", "p-b1-on", "p-b1-on", 0),
            ("k-a1-a2proj", "u-bob", "org-a", "tm-a1", "p-a2-on", None, 0),
            ("k-a1-defaultproj", "u-bob", "org-a", "tm-a1", None, "p-b1-on", 0),
            ("k-a1-teampure", None, "org-a", "tm-a1", None, None, 0),
        ]
        for kid, user_id, org_id, team_id, project_id, default_project_id, sa in extra_keys:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, "
                "organization_id, team_id, project_id, agent_id, is_service_account, default_project_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (kid, "t1", HASH_SENTINEL + "-" + kid, 1, PREFIX_SENTINEL + "-" + kid,
                 user_id, org_id, team_id, project_id, None, sa, default_project_id),
            )
        conn.commit()
        conn.close()

        base_a1_keys = {
            "k-a1-on", "k-a1-offproj", "k-a1-disabled", "k-a1-team",
            "k-a1-crossproj", "k-a1-a2proj", "k-a1-defaultproj", "k-a1-teampure",
        }
        hidden_project_markers = ("p-b1-on", "p-a2-on")
        hidden_cross_markers = hidden_project_markers + ("tm-b1", "tm-b2", "org-b", "合作方", "u-erin")

        def assert_visible_key_attribution(keys, *, team_id, org_id, visible_projects, masked_ids):
            for key in keys:
                self.assertTrue(set(key) <= KEY_WHITELIST, (team_id, key["id"], sorted(key)))
                for forbidden in ("team_name", "project_name", "subject_name", "scope_id"):
                    self.assertNotIn(forbidden, key, (team_id, key["id"], forbidden))
                self.assertEqual(key.get("team_id"), team_id, "可见行内 team_id 只指向当前可见团队")
                self.assertEqual(key.get("organization_id"), org_id, "可见密钥归属组织在绑定组织内")
                self.assertIsNone(key.get("default_project_id"), "跨范围默认归属 default_project_id 清空")
                if key["id"] in masked_ids:
                    self.assertIsNone(key.get("project_id"), (key["id"], "范围外项目标识必须清空为 null"))
                elif key.get("project_id") is not None:
                    self.assertIn(key["project_id"], visible_projects, key["id"])
                self.assertNotIn(key.get("subject_id"), ("tm-b1", "tm-b2", "u-erin", "p-b1-on", "p-a2-on"),
                                 "subject_id 不指向可见范围外主体")

        # ── 受限角色 org_admin_a：可见范围 org-a；跨范围团队/项目/归属标识不出现且计数不变 ──
        self._use("org_admin_a")
        _, listing = await self._get_json("/api/teams")
        self.assertEqual({row["id"] for row in listing["teams"]}, ORG_A_TEAMS)
        for row in listing["teams"]:
            self.assertEqual(row["organization_id"], "org-a")
            self.assertEqual(row["organization_name"], "研发部")
        listing_text = json.dumps(listing, ensure_ascii=False)
        for marker in ("tm-b1", "tm-b2", "tm-c1", "tm-free", "tm-ghost-org", "org-b", "org-c",
                       "org-ghost", "合作方", "团队 B1"):
            self.assertNotIn(marker, listing_text, "受限角色目录响应不出现范围外团队/组织标识")
        row_a1 = next(row for row in listing["teams"] if row["id"] == "tm-a1")
        row_a2 = next(row for row in listing["teams"] if row["id"] == "tm-a2")
        self.assertEqual(row_a1["key_count"], 8, "新增可见密钥计入计数（含指向范围外项目的可见行）")
        self.assertEqual(row_a1["project_count"], 2, "项目计数不变，不含范围外项目")
        self.assertEqual(row_a1["member_count"], 7)
        self.assertEqual(row_a2["project_count"], 0)
        self.assertEqual(row_a2["key_count"], 2)

        _, detail_a1 = await self._get_json("/api/teams/tm-a1")
        keys_a1 = {key["id"]: key for key in detail_a1["keys"]}
        self.assertEqual(set(keys_a1), base_a1_keys)
        self.assertEqual({p["id"] for p in detail_a1["projects"]}, {"p-a1-on", "p-a1-off"})
        self.assertEqual(row_a1["key_count"], len(detail_a1["keys"]))
        self.assertEqual(row_a1["project_count"], len(detail_a1["projects"]))
        self.assertEqual(row_a1["member_count"], len(detail_a1["members"]))
        assert_visible_key_attribution(
            detail_a1["keys"], team_id="tm-a1", org_id="org-a",
            visible_projects={"p-a1-on", "p-a1-off"},
            masked_ids={"k-a1-crossproj", "k-a1-a2proj", "k-a1-defaultproj"},
        )
        self.assertEqual(keys_a1["k-a1-on"]["project_id"], "p-a1-on", "可见范围内项目标识保留")
        self.assertEqual(keys_a1["k-a1-offproj"]["project_id"], "p-a1-off")
        self.assertEqual(keys_a1["k-a1-team"]["team_id"], "tm-a1")
        self.assertEqual(keys_a1["k-a1-team"]["subject_id"], "tm-a1", "可见团队主体标识保留")
        self.assertEqual(keys_a1["k-a1-teampure"]["team_id"], "tm-a1")
        self.assertEqual(keys_a1["k-a1-teampure"]["subject_id"], "tm-a1",
                         "可见团队下的纯团队密钥保留可见主体标识，不残留不可见团队/项目编号")
        for key_id in ("k-a1-team", "k-a1-teampure"):
            self.assertNotIn("subject_name", keys_a1[key_id])
            self.assertNotIn("team_name", keys_a1[key_id])
        for key in detail_a1["keys"]:
            self.assertNotIn(key.get("subject_id"), ("tm-b1", "tm-b2", "u-erin"),
                             "subject_id 不残留可见范围外团队/成员编号")
        detail_text = json.dumps(detail_a1, ensure_ascii=False)
        for marker in hidden_cross_markers + ("k-b1-on", "k-b1-team", "k-a2-on", "k-a2-off"):
            self.assertNotIn(marker, detail_text, "受限角色团队详情不出现范围外标识")
        self._assert_no_secrets(detail_a1)
        # 成员行：可见团队成员保留（T5/T13），不返回预算 scope_id 或其他团队/成员预算标识。
        member_ids = {member["user_id"] for member in detail_a1["members"]}
        self.assertIn("u-dave", member_ids, "可见团队成员行保留展示（跨组织成员仍属本团队成员）")
        for member in detail_a1["members"]:
            self.assertNotIn("scope_id", member)
            self.assertNotIn("organization_id", member)
            if member.get("budget") is not None:
                self.assertEqual(set(member["budget"]), BUDGET_FIELDS, "成员预算只投影数值字段")
                self.assertNotIn("scope_id", member["budget"])
            member_text = json.dumps(member, ensure_ascii=False)
            for marker in ("scope_id", "tm-a2:u-alice", "tm-b1:u-erin", "tm-missing:u-ghost"):
                self.assertNotIn(marker, member_text, "成员行不返回其他团队成员/团队的预算标识")

        # 对话 team_detail 与 A2UI 同口径：隐藏标识不出现、计数一致、项目为空显示占位「—」。
        chat_a1 = self._team_detail("tm-a1", role="org_member", ctx=self.ctx)
        self.assertTrue(chat_a1.get("ok"), chat_a1)
        self.assertEqual({key["id"] for key in chat_a1["keys"]}, base_a1_keys)
        self.assertEqual(chat_a1["member_count"], len(detail_a1["members"]))
        self.assertEqual(chat_a1["project_count"], len(detail_a1["projects"]))
        self.assertEqual(chat_a1["key_count"], len(detail_a1["keys"]))
        self.assertEqual(chat_a1["members"], detail_a1["members"])
        for key in chat_a1["keys"]:
            if key["id"] in ("k-a1-crossproj", "k-a1-a2proj", "k-a1-defaultproj"):
                self.assertIsNone(key.get("project_id"))
        chat_text = json.dumps(chat_a1, ensure_ascii=False)
        for marker in hidden_cross_markers:
            self.assertNotIn(marker, chat_text, "受限角色对话团队详情不出现范围外标识")
        blocks, _diag = chat_a2ui.blocks_for_tool("team_detail", chat_a1, "p483")
        blocks_text = json.dumps(blocks, ensure_ascii=False)
        for marker in hidden_cross_markers:
            self.assertNotIn(marker, blocks_text, "A2UI 团队详情不出现范围外标识")
        key_table = next(block for block in blocks if block.get("id") == "p483-team-keys")
        a2ui_keys = {row[0]: row for row in key_table["rows"]}
        self.assertEqual(a2ui_keys["k-a1-crossproj"][2], "—", "密钥项目字段清空后在 A2UI 显示占位「—」")
        self.assertEqual(a2ui_keys["k-a1-a2proj"][2], "—")
        self.assertEqual(a2ui_keys["k-a1-on"][2], "p-a1-on")
        self.assertEqual(a2ui_keys["k-a1-teampure"][1], "—", "纯团队密钥归属用户为空时 A2UI 显示「—」")
        self.assertEqual(a2ui_keys["k-a1-teampure"][2], "—", "纯团队密钥项目为空时 A2UI 显示「—」")
        overview_table = next(block for block in blocks if block.get("id") == "p483-team-overview")
        self.assertEqual(overview_table["rows"][0][3], "研发部", "A2UI 概览组织列只展示可见团队自身组织名")

        # 同组织但停用团队项目 p-a2-on 对 org_admin_a 不在可见项目内：密钥可见但项目标识清空。
        _, detail_a2 = await self._get_json("/api/teams/tm-a2")
        self.assertEqual(detail_a2["projects"], [])
        keys_a2 = {key["id"]: key for key in detail_a2["keys"]}
        self.assertEqual(set(keys_a2), {"k-a2-on", "k-a2-off"})
        for key in detail_a2["keys"]:
            self.assertIsNone(key.get("project_id"), "范围外项目标识清空为 null")
            self.assertEqual(key.get("team_id"), "tm-a2")
            self.assertNotIn("team_name", key)
            self.assertNotIn("project_name", key)
        a2_text = json.dumps(detail_a2, ensure_ascii=False)
        self.assertNotIn("p-a2-on", a2_text, "详情响应文本不出现范围外项目编号")
        self.assertEqual(row_a2["key_count"], len(detail_a2["keys"]))
        self.assertEqual(row_a2["project_count"], len(detail_a2["projects"]))
        chat_a2 = self._team_detail("tm-a2", role="org_member", ctx=self.ctx)
        self.assertTrue(chat_a2.get("ok"), chat_a2)
        self.assertEqual(chat_a2["project_count"], 0)
        self.assertEqual(chat_a2["key_count"], 2)
        self.assertNotIn("p-a2-on", json.dumps(chat_a2, ensure_ascii=False))
        for key in chat_a2["keys"]:
            self.assertIsNone(key.get("project_id"))

        # 对话 list_teams 与 A2UI 团队表同可见范围，不出现范围外团队/组织名。
        chat_list = self._list_teams({}, role="org_member", ctx=self.ctx)
        self.assertTrue(chat_list.get("ok"), chat_list)
        self.assertEqual({row["id"] for row in chat_list["teams"]}, ORG_A_TEAMS)
        list_blocks, _ = chat_a2ui.blocks_for_tool("list_teams", chat_list, "p483")
        list_text = json.dumps(list_blocks, ensure_ascii=False)
        for marker in ("tm-b1", "tm-b2", "合作方", "团队 B1"):
            self.assertNotIn(marker, list_text)
        self.assertIn("研发部", list_text)

        # ── 受限角色 org_member / team_admin / internal_member：可见性与计数不变 ──
        self._use("org_member_a")
        _, member_listing = await self._get_json("/api/teams")
        member_row = next(row for row in member_listing["teams"] if row["id"] == "tm-a1")
        self.assertEqual(member_row["key_count"], 2, "跨范围项目密钥对组织成员仍不可见，计数不变")
        self.assertEqual(member_row["project_count"], 2)
        _, member_detail = await self._get_json("/api/teams/tm-a1")
        self.assertEqual({key["id"] for key in member_detail["keys"]}, {"k-a1-on", "k-a1-disabled"})
        self.assertEqual(member_row["key_count"], len(member_detail["keys"]))
        member_detail_text = json.dumps(member_detail, ensure_ascii=False)
        for marker in ("k-a1-crossproj", "k-a1-a2proj", "k-a1-defaultproj") + hidden_project_markers:
            self.assertNotIn(marker, member_detail_text)
        for key in member_detail["keys"]:
            self.assertEqual(key.get("project_id"), "p-a1-on")
            self.assertIsNone(key.get("default_project_id"))
        chat_member = self._team_detail("tm-a1", role="org_member", ctx=self.ctx)
        self.assertTrue(chat_member.get("ok"), chat_member)
        self.assertEqual(chat_member["key_count"], 2)
        self.assertEqual({key["id"] for key in chat_member["keys"]}, {"k-a1-on", "k-a1-disabled"})

        self._use("team_admin_a")
        _, admin_listing = await self._get_json("/api/teams")
        admin_row = next(row for row in admin_listing["teams"] if row["id"] == "tm-a1")
        self.assertEqual(admin_row["key_count"], 8, "团队管理员可看本管理团队密钥，计数含可见行")
        self.assertEqual(admin_row["project_count"], 2)
        _, admin_detail = await self._get_json("/api/teams/tm-a1")
        admin_keys = {key["id"]: key for key in admin_detail["keys"]}
        self.assertEqual(set(admin_keys), base_a1_keys)
        assert_visible_key_attribution(
            admin_detail["keys"], team_id="tm-a1", org_id="org-a",
            visible_projects={"p-a1-on", "p-a1-off"},
            masked_ids={"k-a1-crossproj", "k-a1-a2proj", "k-a1-defaultproj"},
        )
        admin_text = json.dumps(admin_detail, ensure_ascii=False)
        for marker in hidden_cross_markers:
            self.assertNotIn(marker, admin_text, "团队管理员可见行内跨范围归属标识同样清空")

        self._use("internal_member_a")
        _, int_listing = await self._get_json("/api/teams")
        int_row = next(row for row in int_listing["teams"] if row["id"] == "tm-a1")
        self.assertEqual(int_row["key_count"], 2, "内部成员可见密钥计数不变")
        _, int_detail = await self._get_json("/api/teams/tm-a1")
        self.assertEqual({key["id"] for key in int_detail["keys"]}, {"k-a1-on", "k-a1-disabled"})
        self.assertNotIn("p-b1-on", json.dumps(int_detail, ensure_ascii=False))

        # ── 反向绑定视角 org_admin_b：只看到 org-b 团队，不出现 org-a 团队/组织/项目标识 ──
        self._use("org_admin_b")
        _, b_listing = await self._get_json("/api/teams")
        self.assertEqual({row["id"] for row in b_listing["teams"]}, ORG_B_TEAMS)
        for row in b_listing["teams"]:
            self.assertEqual(row["organization_id"], "org-b")
            self.assertEqual(row["organization_name"], "合作方")
        b_listing_text = json.dumps(b_listing, ensure_ascii=False)
        for marker in ("tm-a1", "tm-a2", "tm-c1", "tm-free", "org-a", "研发部", "团队 A1"):
            self.assertNotIn(marker, b_listing_text)
        b_row = next(row for row in b_listing["teams"] if row["id"] == "tm-b1")
        self.assertEqual(b_row["key_count"], 2)
        self.assertEqual(b_row["project_count"], 1)
        _, b_detail = await self._get_json("/api/teams/tm-b1")
        self.assertEqual(b_detail["team"]["organization_id"], "org-b")
        self.assertEqual(b_detail["team"]["organization_name"], "合作方")
        self.assertEqual({p["id"] for p in b_detail["projects"]}, {"p-b1-on"})
        b_keys = {key["id"]: key for key in b_detail["keys"]}
        self.assertEqual(set(b_keys), {"k-b1-on", "k-b1-team"})
        self.assertEqual(b_keys["k-b1-on"].get("project_id"), "p-b1-on")
        self.assertEqual(b_keys["k-b1-team"].get("team_id"), "tm-b1")
        self.assertEqual(b_keys["k-b1-team"].get("subject_id"), "tm-b1")
        self.assertEqual(b_row["key_count"], len(b_detail["keys"]))
        self.assertEqual(b_row["project_count"], len(b_detail["projects"]))
        b_text = json.dumps(b_detail, ensure_ascii=False)
        for marker in ("tm-a1", "tm-a2", "org-a", "研发部", "p-a1-on", "k-a1-on"):
            self.assertNotIn(marker, b_text)
        b_chat_list = self._list_teams({}, role="org_member", ctx=self.ctx)
        self.assertTrue(b_chat_list.get("ok"), b_chat_list)
        self.assertEqual({row["id"] for row in b_chat_list["teams"]}, ORG_B_TEAMS)
        b_list_blocks, _ = chat_a2ui.blocks_for_tool("list_teams", b_chat_list, "p483")
        b_list_text = json.dumps(b_list_blocks, ensure_ascii=False)
        self.assertIn("合作方", b_list_text)
        self.assertNotIn("研发部", b_list_text)
        self.assertNotIn("团队 A1", b_list_text)
        b_chat_detail = self._team_detail("tm-b1", role="org_member", ctx=self.ctx)
        self.assertTrue(b_chat_detail.get("ok"), b_chat_detail)
        self.assertEqual({p["id"] for p in b_chat_detail["projects"]}, {"p-b1-on"})
        self.assertEqual({key["id"] for key in b_chat_detail["keys"]}, {"k-b1-on", "k-b1-team"})

        # ── 内部不受限角色（运维/成本管理员/内部只读）：与平台超管一致保持原始展示 ──
        for role_name in ("ops", "cost_admin", "internal_readonly"):
            with self.subTest(internal_role=role_name):
                self._use(role_name, "internal")
                _, internal_listing = await self._get_json("/api/teams")
                self.assertEqual({row["id"] for row in internal_listing["teams"]}, ALL_TEAMS)
                _, internal_detail = await self._get_json("/api/teams/tm-a1")
                internal_keys = {key["id"]: key for key in internal_detail["keys"]}
                self.assertEqual(set(internal_keys), base_a1_keys)
                self.assertEqual(internal_keys["k-a1-crossproj"].get("project_id"), "p-b1-on")
                self.assertEqual(internal_keys["k-a1-a2proj"].get("project_id"), "p-a2-on")
                internal_chat = self._team_detail("tm-a1", role=role_name, ctx=self.ctx)
                self.assertTrue(internal_chat.get("ok"), internal_chat)
                internal_chat_keys = {key["id"]: key for key in internal_chat["keys"]}
                self.assertEqual(internal_chat_keys["k-a1-crossproj"].get("project_id"), "p-b1-on")

        # ── 平台超管：保持原始展示（团队/组织与密钥归属字段均不脱敏） ──
        self._use_root()
        _, root_listing = await self._get_json("/api/teams")
        root_rows = {row["id"]: row for row in root_listing["teams"]}
        self.assertEqual(set(root_rows), ALL_TEAMS)
        self.assertEqual(root_rows["tm-b1"]["organization_id"], "org-b")
        self.assertEqual(root_rows["tm-b1"]["organization_name"], "合作方")
        self.assertEqual(root_rows["tm-a1"]["organization_id"], "org-a")
        self.assertEqual(root_rows["tm-a1"]["organization_name"], "研发部")
        self.assertIsNone(root_rows["tm-free"]["organization_id"])
        self.assertIsNone(root_rows["tm-free"]["organization_name"])
        self.assertEqual(root_rows["tm-ghost-org"]["organization_id"], "org-ghost")
        self.assertIsNone(root_rows["tm-ghost-org"]["organization_name"])
        self.assertEqual(root_rows["tm-a1"]["key_count"], 8)

        _, root_detail = await self._get_json("/api/teams/tm-a1")
        root_keys = {key["id"]: key for key in root_detail["keys"]}
        self.assertEqual(set(root_keys), base_a1_keys)
        self.assertEqual(root_keys["k-a1-crossproj"].get("project_id"), "p-b1-on",
                         "平台超管保持原始项目归属标识（跨组织项目不清空）")
        self.assertEqual(root_keys["k-a1-a2proj"].get("project_id"), "p-a2-on",
                         "平台超管保持原始项目归属标识（停用团队项目不清空）")
        self.assertEqual(root_keys["k-a1-on"].get("project_id"), "p-a1-on")
        self.assertEqual(root_keys["k-a1-team"].get("team_id"), "tm-a1")
        self.assertEqual(root_keys["k-a1-team"].get("subject_id"), "tm-a1")
        self.assertEqual(root_keys["k-a1-teampure"].get("subject_id"), "tm-a1")
        if "default_project_id" in root_keys["k-a1-crossproj"]:
            self.assertEqual(root_keys["k-a1-crossproj"]["default_project_id"], "p-b1-on",
                             "平台超管保持原始默认归属标识")
        root_chat = self._team_detail("tm-a1", ctx=self.ctx)
        self.assertTrue(root_chat.get("ok"), root_chat)
        root_chat_keys = {key["id"]: key for key in root_chat["keys"]}
        self.assertEqual(root_chat_keys["k-a1-crossproj"].get("project_id"), "p-b1-on")
        self.assertEqual(root_chat["key_count"], 8)
        root_blocks, _ = chat_a2ui.blocks_for_tool("team_detail", root_chat, "p483")
        root_key_table = next(block for block in root_blocks if block.get("id") == "p483-team-keys")
        root_a2ui_keys = {row[0]: row for row in root_key_table["rows"]}
        self.assertEqual(root_a2ui_keys["k-a1-crossproj"][2], "p-b1-on",
                         "平台超管 A2UI 密钥表保持原始项目归属展示")
        self.assertEqual(root_a2ui_keys["k-a1-teampure"][1], "—")
        self.assertEqual(root_a2ui_keys["k-a1-teampure"][2], "—")
        root_chat_list = self._list_teams({}, ctx=self.ctx)
        self.assertTrue(root_chat_list.get("ok"), root_chat_list)
        root_list_blocks, _ = chat_a2ui.blocks_for_tool("list_teams", root_chat_list, "p483")
        root_list_text = json.dumps(root_list_blocks, ensure_ascii=False)
        self.assertIn("团队 B1", root_list_text)
        self.assertIn("合作方", root_list_text)
        _, root_b1 = await self._get_json("/api/teams/tm-b1")
        self.assertEqual(root_b1["team"]["organization_id"], "org-b")
        self.assertEqual(root_b1["team"]["organization_name"], "合作方")
        b1_keys = {key["id"]: key for key in root_b1["keys"]}
        self.assertEqual(b1_keys["k-b1-on"].get("project_id"), "p-b1-on")
        self.assertEqual(b1_keys["k-b1-team"].get("team_id"), "tm-b1")
        self.assertEqual(b1_keys["k-b1-team"].get("subject_id"), "tm-b1")
        self._assert_no_secrets(root_detail)
        self._assert_no_secrets(root_chat)


    async def test_ac3_team_detail_timeline_restricted_no_out_of_scope_project_or_key_ids(self):
        # 设计补充（a65555e7）时间线行：沿用 #136/#143 既有规则、不新增字段；受限角色团队详情
        # timeline 的变更/用量事件不出现范围外项目/密钥编号；平台超管保持既有字段与原始展示。
        # 本用例只在临时库内追加时间线夹具（不改既有用例样本）；时间戳相对当前时刻生成。
        ts_on = (self.now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_cross = (self.now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_visible_change = (self.now - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_events (
                request_id TEXT, ts TEXT, model TEXT, status_code INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, virtual_key_id TEXT,
                team_id TEXT, org_id TEXT, project_id TEXT
            );
            """
        )
        conn.executemany(
            "INSERT INTO usage_events (request_id, ts, model, status_code, tokens_in, tokens_out, "
            "virtual_key_id, team_id, org_id, project_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                ("req-on-483", ts_on, "m-alpha", 200, 10, 5, "k-a1-on", "tm-a1", "org-a", "p-a1-on"),
                ("req-cross-483", ts_cross, "m-alpha", 200, 1, 1, "k-b1-on", "tm-a1", "org-b", "p-b1-on"),
            ],
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.registry)
        conn.executemany(
            "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, "
            "result, category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("c-a1-visible-483", "", ts_visible_change, "root", "", "团队变更",
                 '[{"op":"team.upsert","id":"tm-a1"}]', "applied", "permission", "org-a", "",
                 '[{"op":"team.upsert","id":"tm-a1"}]'),
                ("c-cross-org-483", "", ts_cross, "root", "", "跨组织团队变更",
                 '[{"op":"key.rotate","id":"tm-a1","key_id":"k-b1-on","project_id":"p-b1-on"}]',
                 "applied", "permission", "org-b", "",
                 '[{"op":"key.rotate","id":"tm-a1"}]'),
            ],
        )
        conn.commit()
        conn.close()

        change_event_keys = {"source", "ts", "change_id", "category", "actor", "reason", "result", "ops"}
        usage_event_keys = {"source", "ts", "request_id", "model", "status_code", "tokens_in",
                            "tokens_out", "virtual_key_id"}

        # 绑定组织管理员 org-a：仅本组织事件；跨组织事件与范围外编号不出现。
        self._use("org_admin_a")
        _, detail = await self._get_json("/api/teams/tm-a1")
        timeline = detail["timeline"]
        change_events = [e for e in timeline if e.get("source") == "change"]
        usage_events = [e for e in timeline if e.get("source") == "usage"]
        self.assertEqual({e["change_id"] for e in change_events}, {"c-a1-visible-483"})
        self.assertEqual({e["request_id"] for e in usage_events}, {"req-on-483"})
        for event in change_events:
            self.assertEqual(set(event), change_event_keys, "变更事件沿用既有字段，不新增字段")
            self.assertEqual(event["ops"], ["team.upsert"])
        for event in usage_events:
            self.assertEqual(set(event), usage_event_keys, "用量事件沿用既有字段，不新增字段")
            self.assertNotIn("project_id", event)
        timeline_text = json.dumps(timeline, ensure_ascii=False)
        for marker in ("p-b1-on", "k-b1-on", "req-cross-483", "c-cross-org-483", '"key_id"', '"project_id"'):
            self.assertNotIn(marker, timeline_text, "受限角色时间线不出现范围外项目/密钥编号或新增字段")

        # 组织成员/团队管理员/内部成员无 audit.read 与 usage.events.read：不返回变更/用量事件，零外泄。
        for name in ("org_member_a", "team_admin_a", "internal_member_a"):
            with self.subTest(account=name):
                self._use(name)
                _, member_detail = await self._get_json("/api/teams/tm-a1")
                member_timeline = member_detail["timeline"]
                self.assertFalse(
                    [e for e in member_timeline if e.get("source") in ("change", "usage")],
                    "无审计/用量事件权限的受限角色不返回变更与用量事件",
                )
                member_text = json.dumps(member_timeline, ensure_ascii=False)
                for marker in ("p-b1-on", "p-a2-on", "k-b1-on", "k-a1-offproj",
                               "req-cross-483", "c-cross-org-483"):
                    self.assertNotIn(marker, member_text)

        # 平台超管：既有字段原样返回，raw 展示跨组织事件且不新增 project_id 等字段。
        self._use_root()
        _, root_detail = await self._get_json("/api/teams/tm-a1")
        root_timeline = root_detail["timeline"]
        root_changes = {e["change_id"]: e for e in root_timeline if e.get("source") == "change"}
        root_usage = {e["request_id"]: e for e in root_timeline if e.get("source") == "usage"}
        self.assertIn("c-a1-visible-483", root_changes)
        self.assertIn("c-cross-org-483", root_changes)
        self.assertIn("req-on-483", root_usage)
        self.assertIn("req-cross-483", root_usage)
        self.assertEqual(set(root_changes["c-cross-org-483"]), change_event_keys)
        self.assertEqual(root_changes["c-cross-org-483"]["ops"], ["key.rotate"],
                         "变更事件只给 op 名，不带出 key_id/project_id")
        self.assertEqual(set(root_usage["req-cross-483"]), usage_event_keys)
        self.assertEqual(root_usage["req-cross-483"]["virtual_key_id"], "k-b1-on",
                         "平台超管保持既有原始事件字段")
        self.assertNotIn("project_id", root_usage["req-cross-483"])
        self._assert_no_secrets(root_detail)


if __name__ == "__main__":
    unittest.main()
