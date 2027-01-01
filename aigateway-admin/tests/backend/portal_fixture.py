"""门户 / 权限 / 配额 / 影响面域测试共用夹具（临时库 + ASGI 真路由 + 会话桩）。"""

from __future__ import annotations

import hashlib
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
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore

PASSWORD = "StrongPassw0rd!"
HASH_A = hashlib.sha256(b"sk-portal-a").hexdigest()
HASH_B = hashlib.sha256(b"sk-portal-b").hexdigest()
HASH_NULL_ORG = hashlib.sha256(b"sk-portal-null").hexdigest()

def utc_today():
    """按调用时刻取当前 UTC 日期，避免模块加载时固化日期随跨日漂移。"""
    return datetime.now(timezone.utc).date()


class FakeGatewayResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


DEFAULT_GATEWAY_SNAPSHOT = {
    "loaded_at": "2026-12-30T00:00:00Z",
    "in_sync": True,
    "changed_categories": [],
    "db_error_text": None,
}


class FakeGatewayClient:
    def __init__(self, response, snapshot=None):
        self.response = response
        self.snapshot = snapshot
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        self.calls.append((url, headers, None))
        if self.snapshot is not None:
            return self.snapshot
        return FakeGatewayResponse(200, dict(DEFAULT_GATEWAY_SNAPSHOT))

    async def post(self, url, headers=None, json=None):
        self.calls.append((url, headers, json))
        return self.response


def expected_chat_tool_count(role: str | None) -> int:
    """按权限矩阵推导 `/api/chat/info` 对该角色应返回的工具数，避免硬编码全局计数漂移。"""
    from server.auth import permissions as perm
    from server.chat import routes as chat_routes
    from server.chat import tools as chat_tools
    from server.chat import write as chat_write

    full_audit = perm.audit_filter_for(role) is None
    total = 0
    for item in chat_tools.DECLARATIONS:
        name = item["name"]
        if not perm.evaluate(role, perm.READ_TOOL_ACTIONS.get(name, "")).allowed:
            continue
        if name == "list_auth_events" and not full_audit:
            continue
        total += 1
    for item in chat_write.tool_schemas():
        name = item["function"]["name"]
        kind = name[len("propose_"):] if name.startswith("propose_") else ""
        if name in chat_routes.PROPOSAL_DECISION_TOOLS:
            if (
                perm.evaluate(role, "config.write").allowed
                or perm.evaluate(role, "price.write").allowed
            ):
                total += 1
            continue
        action = perm.WRITE_KIND_ACTIONS.get(kind)
        if action and perm.evaluate(role, action).allowed:
            if all(
                perm.evaluate(role, extra).allowed
                for extra in perm.WRITE_KIND_EXTRA_ACTIONS.get(kind, ())
            ):
                total += 1
    if (
        perm.evaluate(role, "config.write").allowed
        or perm.evaluate(role, "key.write").allowed
    ):
        total += 1
    return total


class PortalTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root_acc, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.perm.set_role(root_acc["id"], "platform_admin", updated_by="test")
        self.root_id = root_acc["id"]
        ext_acc, ext_invite = self.store.create_account("ext", "external", "外部", created_by=self.root_id)
        self.store.accept_invite(ext_invite["token"], PASSWORD)
        self.ext_id = ext_acc["id"]
        ext2_acc, ext2_invite = self.store.create_account("ext2", "external", "外部二", created_by=self.root_id)
        self.store.accept_invite(ext2_invite["token"], PASSWORD)
        self.ext2_id = ext2_acc["id"]

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER);
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                model_kind TEXT, priority INTEGER, enabled INTEGER,
                context_window INTEGER, max_output_tokens INTEGER,
                effort_levels TEXT, effort_default TEXT, input_modalities TEXT
            );
            CREATE TABLE model_groups (
                id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER,
                default_context_window INTEGER, default_max_output_tokens INTEGER,
                sort_strategy TEXT, sort_order INTEGER
            );
            CREATE TABLE model_group_visibility (model_group_id TEXT, org_id TEXT);
            CREATE TABLE quota_policies (
                scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month',
                max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER,
                rpm INTEGER, tpm INTEGER, concurrency INTEGER,
                limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert',
                reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id)
            );
            INSERT INTO providers VALUES ('p-a', 'Provider A', 1);
            INSERT INTO providers VALUES ('p-b', 'Provider B', 1);
            INSERT INTO providers VALUES ('p-off', 'Provider Off', 0);
            INSERT INTO endpoints VALUES ('e-alpha-chat','p-a','m-alpha','openai_chat','chat',10,1,64000,4096,'["low","high"]','high','["text"]');
            INSERT INTO endpoints VALUES ('e-alpha-ant','p-a','m-alpha','anthropic_messages','chat',5,1,64000,4096,'["low"]','low','["text"]');
            INSERT INTO endpoints VALUES ('e-beta','p-a','m-beta','openai_chat','chat',10,1,32000,2048,NULL,NULL,NULL);
            INSERT INTO endpoints VALUES ('e-gamma','p-b','m-gamma','openai_chat','chat',10,1,128000,8192,NULL,NULL,NULL);
            INSERT INTO endpoints VALUES ('e-delta','p-b','m-delta','openai_chat','chat',10,1,8000,1000,NULL,NULL,NULL);
            INSERT INTO endpoints VALUES ('e-offline','p-off','m-gamma','openai_chat','chat',1,1,128000,8192,NULL,NULL,NULL);
            INSERT INTO model_groups VALUES ('m-alpha','Alpha','说明 alpha',1,64000,4096,'priority',5);
            INSERT INTO model_groups VALUES ('m-beta','Beta','说明 beta',0,32000,2048,'priority',1);
            INSERT INTO model_groups VALUES ('m-gamma','Gamma','说明 gamma',1,128000,8192,'priority',2);
            INSERT INTO model_groups VALUES ('m-delta','Delta','说明 delta',1,8000,1000,'priority',NULL);
            INSERT INTO model_group_visibility VALUES ('m-alpha','org-a');
            INSERT INTO model_group_visibility VALUES ('m-delta','org-b');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('org','org-a','month',NULL,100000,100,'soft','alert');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('org','org-b','month',NULL,NULL,200,'hard','reject');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('team','tm-a','month',NULL,NULL,50,'soft','alert');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('project','p-a','month',NULL,NULL,40,'soft','alert');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('project','p-b','month',NULL,NULL,30,'soft','alert');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('key','k-a','month',NULL,NULL,10,'soft','alert');
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('team_member','tm-a:sub-a','month',NULL,NULL,5,'soft','alert');
            """
        )
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            f"""
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER, status TEXT);
            CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER, PRIMARY KEY (user_id, organization_id));
            CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER);
            CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER, PRIMARY KEY (team_id, user_id));
            CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER);
            CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER, kill_switch INTEGER DEFAULT 0);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER, key_prefix TEXT,
                expires_at TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
                user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,
                agent_id TEXT, is_service_account INTEGER DEFAULT 0
            );
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');
            INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部');
            INSERT INTO organizations VALUES ('org-c','t1','external',1,'无用量组织');
            INSERT INTO users VALUES ('sub-a','t1','internal','alice','alice','alice',1,'active');
            INSERT INTO users VALUES ('sub-b','t1','internal','bob','bob','bob',1,'active');
            INSERT INTO organization_memberships VALUES ('sub-a','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('sub-b','org-b','org_member',1);
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1);
            INSERT INTO teams VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1);
            INSERT INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1);
            INSERT INTO projects VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-a','t1','{HASH_A}',1,'agw-aaa','[]','sub-a','org-a','tm-a','p-a');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-b','t1','{HASH_B}',1,'agw-bbb','[]','sub-b','org-b','tm-b','p-b');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-null','t1','{HASH_NULL_ORG}',1,'agw-nnn','[]','sub-a',NULL,NULL,NULL);
            """
        )
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT,
                PRIMARY KEY(day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
            );
            CREATE TABLE rejected_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
                status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT,
                client_id TEXT, detail TEXT, organization_id TEXT
            );
            INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
            """
        )
        today_date = utc_today()
        today = today_date.isoformat()
        d6 = (today_date - timedelta(days=6)).isoformat()
        d7 = (today_date - timedelta(days=7)).isoformat()
        d3 = (today_date - timedelta(days=3)).isoformat()
        daily = [
            (today, "org-a", "internal", "p-a", "", "k-a", "m-alpha", "p-a", "e-alpha-chat", 200, 5, 0, 0, 50, 20, 0, 0, today + "T08:00:00Z"),
            (today, "org-b", "external", "p-b", "", "k-b", "m-gamma", "p-b", "e-gamma", 500, 7, 7, 0, 70, 30, 0, 0, today + "T09:00:00Z"),
            (d6, "org-a", "internal", "p-a", "", "k-a", "m-alpha", "p-a", "e-alpha-chat", 500, 1, 1, 0, 10, 5, 0, 0, d6 + "T08:00:00Z"),
            (d7, "org-a", "internal", "p-a", "", "k-a", "m-alpha", "p-a", "e-alpha-chat", 200, 100, 0, 0, 1000, 500, 0, 0, d7 + "T08:00:00Z"),
            (d3, "org-b", "external", "p-b", "", "k-b", "m-gamma", "p-b", "e-gamma", 200, 3, 0, 0, 30, 10, 0, 0, d3 + "T09:00:00Z"),
        ]
        conn.executemany("INSERT INTO usage_daily VALUES (" + ",".join("?" * 18) + ")", daily)
        rejected = [
            ("2026-12-19T01:00:00Z", "r1", "/v1/chat/completions", 401, "unknown_key", "agw-aaa", "127.0.0.1", "c1", "{}", "org-a"),
            ("2026-12-19T02:00:00Z", "r2", "/v1/chat/completions", 429, "quota_exceeded", "agw-aaa", "127.0.0.1", "c1", "{}", "org-a"),
            ("2026-12-19T03:00:00Z", "r3", "/v1/chat/completions", 429, "quota_exceeded", "agw-bbb", "127.0.0.1", "c2", "{}", "org-b"),
            ("2026-12-19T04:00:00Z", "r4", "/v1/chat/completions", 401, "unknown_key", "agw-ccc", "127.0.0.1", "c3", "{}", None),
            ("2026-12-19T05:00:00Z", "r5", "/v1/messages", 429, "rate_limited", "agw-ccc", "127.0.0.1", "c3", "{}", ""),
            ("2026-12-19T06:00:00Z", "r6", "/v1/chat/completions", 401, "key_expired", "agw-bbb", "127.0.0.1", "c2", "{}", "org-b"),
        ]
        conn.executemany(
            "INSERT INTO rejected_requests(ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail, organization_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            rejected,
        )
        conn.commit(); conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s1",
        }
        self.fake_client = FakeGatewayClient(FakeGatewayResponse(200, {"ok": True}))
        self.gateway_patch = mock.patch.object(
            main, "_gateway_client", side_effect=lambda timeout=10.0: self.fake_client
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
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            self.gateway_patch,
        ]
        for p in self.patches:
            p.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    def _role_of(self, account_id=None):
        if not account_id:
            return self.perm.get_role(self.root_id)
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
            return stored
        derived = bindings.derived_org_role(main, account_id)
        return derived if derived is not None else stored

    def create_internal_account(self, login_name: str, role: str) -> str:
        account, invite = self.store.create_account(login_name, "internal", login_name, created_by=self.root_id)
        self.store.accept_invite(invite["token"], PASSWORD)
        self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

    def add_membership(self, user_id: str, org_id: str, role: str = "org_admin", enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            (user_id, org_id, role, enabled),
        )
        conn.commit(); conn.close()

    def use_account(self, account_id: str, kind: str = "external") -> None:
        self.ctx = {
            "account_id": account_id,
            "login_name": kind,
            "display_name": kind,
            "kind": kind,
            "session_id": "s-" + account_id,
        }

    async def asyncTearDown(self):
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()
