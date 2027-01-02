"""管理面只读路由接口级单测：身份/用量/计价/系统/库存/网关代理（ASGI 真路由 + 临时库）。

不起常驻服务、不起浏览器：登录态用 main._session / _role_of 桩，库全部临时建。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx
from fastapi.responses import JSONResponse

import server.main as main
from server.auth.store import AuthStore
from tests.backend.confirm_fixture import confirm_headers

def _utc_today() -> str:
    """按调用时刻取当前 UTC 日期，避免模块加载时固化日期随跨日漂移。"""
    return datetime.now(timezone.utc).date().isoformat()


def _report_day() -> str:
    """测试夹具的登记库时区是 +08:00，日汇总的「今天」按统计时区算，跨零点前后与 UTC 日可能差一天。"""
    return (datetime.now(timezone.utc) + timedelta(hours=8)).date().isoformat()


def _next_day(day_text: str) -> str:
    """日期字符串的次日，供闭开区间 [今日 00:00, 次日 00:00) 覆盖整天（含 23:59:59）。"""
    return (datetime.fromisoformat(day_text) + timedelta(days=1)).date().isoformat()


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL,
            enabled INTEGER NOT NULL, type TEXT, logo TEXT, logo_color TEXT,
            website TEXT, api_key_url TEXT, sort_order INTEGER,
            credential_mode TEXT, credential_hint TEXT, credential_fingerprint TEXT
        );
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT NOT NULL,
            model_name TEXT NOT NULL, native_format TEXT NOT NULL,
            upstream_model TEXT NOT NULL, base_url TEXT NOT NULL,
            model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL,
            model_version TEXT, context_window INTEGER, max_output_tokens INTEGER,
            input_modalities TEXT, effort_levels TEXT, effort_default TEXT
        );
        CREATE TABLE admin_changes (
            change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT,
            source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL,
            ops_json TEXT NOT NULL DEFAULT '[]', category TEXT NOT NULL DEFAULT 'config',
            scope TEXT, detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """
    )
    conn.execute(
        "INSERT INTO providers(id, name, credential_ref, enabled, type) VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek')"
    )
    conn.execute(
        "INSERT INTO endpoints VALUES ('e1','deepseek','deepseek-v4','openai_chat','deepseek-v4',"
        "'https://api.deepseek.com/v1','chat',10,1,'2026-12-01',64000,8192,'[\"text\"]','[\"low\",\"high\"]','high')"
    )
    conn.execute(
        "INSERT INTO admin_changes(change_id, ts, actor, source_ip, reason, result, ops_json, category, scope, detail, changes_json) "
        "VALUES ('c-config-1','2026-12-18T10:00:00Z','root','127.0.0.1','初始化接入方','applied',"
        "'[{\"op\":\"provider.upsert\"}]','config','c1','配置变更','[]')"
    )
    conn.execute("INSERT INTO settings(key, value) VALUES ('usage.day_offset','+08:00')")
    conn.commit()
    conn.close()


def _keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
            name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, tenant_id TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal',
            login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active'
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member',
            enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
            team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
            enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE dictionary_entries (
            kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL,
            name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id)
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
            default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT,
            allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,
            agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("INSERT INTO organizations VALUES ('org-a','internal',1,'研发部','CC-01','张三','a@example.com','t1')")
    conn.execute("INSERT INTO organizations VALUES ('org-b','external',1,'外部','',NULL,NULL,'t1')")
    conn.execute("INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) VALUES ('sub-a','t1','internal','alice','alice','alice',1,'active')")
    conn.execute("INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) VALUES ('sub-b','t1','internal','bob','bob','bob',0,'disabled')")
    conn.execute("INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('sub-a','org-a','org_member',1)")
    conn.execute("INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('sub-b','org-a','org_member',1)")
    conn.execute("INSERT INTO dictionary_entries VALUES ('application','app1','t1','应用一',1)")
    conn.execute("INSERT INTO dictionary_entries VALUES ('tool','tool1','t1','工具一',1)")
    conn.execute(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id, expires_at, key_prefix, created_at, note, allowed_models, user_id, organization_id, is_service_account) "
        "VALUES ('k1','t1','h1',1,'p1','app1','tool1',NULL,'agw-abc','2026-12-01T00:00:00Z','主密钥','[]','sub-a','org-a',0)"
    )
    conn.execute(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, created_at, allowed_models, user_id, organization_id, is_service_account) "
        "VALUES ('k2','t1','h2',1,'2020-01-01T00:00:00Z','agw-old','2026-12-02T00:00:00Z','[]','sub-b','org-a',0)"
    )
    conn.commit()
    conn.close()

def _usage_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE usage_daily (
            day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL,
            project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
            model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL,
            status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
            rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
            cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
            PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
        );
        CREATE TABLE usage_events (
            request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT,
            subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT,
            tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER,
            tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
            usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER
        );
        CREATE TABLE rejected_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
            status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT, client_id TEXT, detail TEXT
        );
        """
    )
    report_day = _report_day()
    conn.execute("INSERT INTO usage_meta(key, value) VALUES ('day_offset_minutes', '480')")
    conn.execute(
        "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (report_day, "org-a", "internal", "p1", "app1", "k1", "deepseek-v4", "deepseek", "e1",
         200, 3, 0, 0, 120, 60, 10, 0, f"{report_day}T08:00:00Z"),
    )
    conn.execute(
        "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (report_day, "org-b", "external", "", "", "k2", "deepseek-v4", "deepseek", "e1",
         500, 1, 1, 0, 20, 0, 0, 0, f"{report_day}T09:00:00Z"),
    )
    conn.execute(
        "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail) "
        "VALUES (?, 'req-rejected-1', '/v1/messages', 429, 'quota_exceeded', 'agw-abc', '127.0.0.1', 'c1', 'quota exceeded')",
        (f"{report_day}T10:00:00Z",),
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.executemany(
        "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("req-1", now, "org-a", "internal", "user", "sub-a", "k1", "p1", "app1", "tool1",
             "deepseek-v4", "e1", 200, 100, 50, 10, "captured", 900, 120),
            ("req-2", now, "org-b", "external", "", "", "k2", "", "", "",
             "deepseek-v4", "e1", 500, 10, 0, 0, "captured", 1200, 200),
        ],
    )
    conn.commit()
    conn.close()

class ReadRoutesTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        _registry_db(self.registry)
        _keys_db(self.keys)
        _usage_db(self.usage)
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root",
                    "kind": "internal", "session_id": "sess-1", "must_change_password": False}
        self.forward_calls = []
        async def fake_forward(request, path, method, body=None, timeout=10.0):
            self.forward_calls.append((method, path))
            return JSONResponse({"ok": True, "path": path, "method": method})
        self.reloads = []
        async def fake_record_reload(ip, outcome, change_id, actor="admin"):
            self.reloads.append((ip, outcome, change_id, actor))
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
            mock.patch.object(main, "GATEWAY_BIN", ""),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
            mock.patch.object(main, "_forward", side_effect=fake_forward),
            mock.patch.object(main, "_record_reload", side_effect=fake_record_reload),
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


class IdentityAndUsageRoutesTests(ReadRoutesTestBase):
    async def test_identity_read_routes(self):
        keys = await self.client.get("/api/keys")
        self.assertEqual(keys.status_code, 200, keys.text)
        rows = {row["id"]: row for row in keys.json()["keys"]}
        self.assertEqual(set(rows), {"k1", "k2"})
        self.assertTrue(rows["k1"]["enabled"])
        self.assertNotIn("key_hash", rows["k1"])
        self.assertTrue(rows["k1"]["status"])
        self.assertIn("last_used_at", rows["k1"])

        orgs = await self.client.get("/api/organizations")
        self.assertEqual(orgs.status_code, 200, orgs.text)
        org_map = {row["id"]: row for row in orgs.json()["organizations"]}
        self.assertEqual(org_map["org-a"]["subject_count"], 2)
        self.assertEqual(org_map["org-a"]["key_count"], 2)
        self.assertEqual(org_map["org-a"]["enabled_key_count"], 1)
        self.assertEqual(org_map["org-a"]["cost_center"], "CC-01")

        dictionary = await self.client.get("/api/dictionary")
        self.assertEqual(dictionary.status_code, 200, dictionary.text)
        entries = {row["id"]: row for row in dictionary.json()["entries"]}
        self.assertEqual(set(entries), {"app1", "tool1"})
        self.assertEqual(entries["app1"]["default_key_count"], 1)
        self.assertEqual(entries["tool1"]["default_key_count"], 1)
        filtered = await self.client.get("/api/dictionary?kind=application")
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual([row["id"] for row in filtered.json()["entries"]], ["app1"])
        project_kind = await self.client.get("/api/dictionary?kind=project")
        self.assertEqual(project_kind.status_code, 422)
        bad_kind = await self.client.get("/api/dictionary?kind=region")
        self.assertEqual(bad_kind.status_code, 422)

    async def test_identity_routes_without_keys_db(self):
        with mock.patch.object(main, "KEYS_DB", ""):
            for path in ("/api/keys", "/api/organizations"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 503, path)
                self.assertEqual(response.json()["error"], "keys_store_not_configured")

    async def test_usage_routes(self):
        summary = await self.client.get("/api/usage/summary?window_days=1")
        self.assertEqual(summary.status_code, 200, summary.text)
        body = summary.json()
        self.assertEqual(body["total"], 4)
        self.assertEqual(body["failed"], 1)
        self.assertEqual(body["tokens_in"], 140)

        bad = await self.client.get("/api/usage/summary?window_days=0")
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.json()["error"], "invalid_parameters")

        aggregate = await self.client.get("/api/usage/aggregate?window_days=1&group_by=org&limit=10")
        self.assertEqual(aggregate.status_code, 200, aggregate.text)
        self.assertEqual(aggregate.json()["totals"]["calls"], 4)
        self.assertEqual(aggregate.json()["group_by"], ["org"])

        spend = await self.client.get("/api/usage/spend?window_days=1&group_by=org&limit=1")
        self.assertEqual(spend.status_code, 200, spend.text)
        spend_body = spend.json()
        self.assertEqual(spend_body["group_by"], "org")
        self.assertEqual(len(spend_body["rows"]), 1)
        self.assertTrue(spend_body["truncated"])
        self.assertEqual(spend_body["totals"]["calls"], 4)
        bad_spend = await self.client.get("/api/usage/spend?group_by=bogus")
        self.assertEqual(bad_spend.status_code, 422)
        self.assertEqual(bad_spend.json()["error"], "invalid_parameters")

        unpriced = await self.client.get("/api/usage/unpriced?window_days=1&group_by=org&limit=10")
        self.assertEqual(unpriced.status_code, 200, unpriced.text)
        unpriced_body = unpriced.json()
        self.assertEqual(unpriced_body["group_by"], "org")
        self.assertEqual(unpriced_body["totals"]["calls"], 4)
        self.assertEqual(unpriced_body["totals"]["unpriced_calls"], 4)
        self.assertEqual(unpriced_body["totals"]["unpriced_tokens"], 200)
        self.assertEqual(unpriced_body["totals"]["unpriced_ratio"], 1.0)
        self.assertEqual(unpriced_body["totals"]["by_reason"]["missing_price"], 4)
        self.assertEqual({row["id"] for row in unpriced_body["rows"]}, {"org-a", "org-b"})
        bad_unpriced = await self.client.get("/api/usage/unpriced?reason=bogus")
        self.assertEqual(bad_unpriced.status_code, 422)
        self.assertEqual(bad_unpriced.json()["error"], "invalid_parameters")

        facets = await self.client.get("/api/usage/facets")
        self.assertEqual(facets.status_code, 200, facets.text)
        self.assertIn("models", facets.json())

        events = await self.client.get("/api/usage/events?limit=10")
        self.assertEqual(events.status_code, 200, events.text)
        event_body = events.json()
        self.assertEqual(event_body["total"], 2)
        self.assertEqual(event_body["failed"], 1)
        self.assertEqual({r["request_id"] for r in event_body["rows"]}, {"req-1", "req-2"})
        filtered = await self.client.get("/api/usage/events?status=5xx&model=deepseek-v4")
        self.assertEqual(filtered.status_code, 200, filtered.text)
        self.assertEqual([r["request_id"] for r in filtered.json()["rows"]], ["req-2"])
        invalid_status = await self.client.get("/api/usage/events?status=weird")
        self.assertEqual(invalid_status.status_code, 422)
        self.assertEqual(invalid_status.json()["error"], "invalid_status")
        utc_today = _utc_today()
        utc_tomorrow = _next_day(utc_today)
        dated = await self.client.get(
            f"/api/usage/events?from={utc_today}T00:00:00Z&to={utc_tomorrow}T00:00:00Z&org=org-a"
        )
        self.assertEqual(dated.status_code, 200, dated.text)
        self.assertEqual(dated.json()["total"], 1)

        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO model_prices(id, version, provider_id, model, native_format, currency, "
            "input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros, "
            "effective_from, effective_to, note, created_at, change_id) "
            "VALUES('price-v4', 1, 'deepseek', 'deepseek-v4', 'openai_chat', 'USD', "
            "1000000, 2000000, 500000, NULL, '2026-01-01T00:00:00Z', NULL, '', "
            "'2026-12-01T00:00:00Z', 'c-1')"
        )
        conn.commit()
        conn.close()

        found = await self.client.get("/api/usage/events/by-request/req-1")
        self.assertEqual(found.status_code, 200, found.text)
        found_body = found.json()
        self.assertIn("sampled_at", found_body)
        self.assertEqual(found_body["event"]["request_id"], "req-1")
        self.assertEqual(found_body["event"]["status_code"], 200)
        self.assertEqual(found_body["event"]["tokens_out"], 50)
        self.assertEqual(found_body["estimated_cost"], {"estimated_cost_micros": 195, "currency": "USD"})
        self.assertIsNone(found_body["rejected"])
        missing = await self.client.get("/api/usage/events/by-request/req-missing")
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertIsNone(missing.json()["event"])
        self.assertIsNone(missing.json()["rejected"])
        self.assertIsNone(missing.json()["estimated_cost"])
        rejected = await self.client.get("/api/usage/events/by-request/req-rejected-1")
        self.assertEqual(rejected.status_code, 200, rejected.text)
        rejected_body = rejected.json()
        self.assertIsNone(rejected_body["event"])
        self.assertIsNone(rejected_body["estimated_cost"])
        self.assertEqual(rejected_body["rejected"]["reason"], "quota_exceeded")
        self.assertEqual(rejected_body["rejected"]["status_code"], 429)
        self.assertEqual(rejected_body["rejected"]["path"], "/v1/messages")
        self.assertNotIn("source_ip", rejected_body["rejected"])
        self.assertNotIn("client_id", rejected_body["rejected"])
        bad_id = await self.client.get("/api/usage/events/by-request/req!bad")
        self.assertEqual(bad_id.status_code, 422)
        self.assertEqual(bad_id.json()["error"], "invalid_request_id")

        with mock.patch.object(main, "USAGE_DB", ""):
            unavailable = await self.client.get("/api/usage/summary?window_days=1")
            self.assertEqual(unavailable.status_code, 503)
            events_unavailable = await self.client.get("/api/usage/events")
            self.assertEqual(events_unavailable.status_code, 503)
            self.assertEqual(events_unavailable.json()["error"], "usage_db_not_configured")
            by_request_unavailable = await self.client.get("/api/usage/events/by-request/req-1")
            self.assertEqual(by_request_unavailable.status_code, 503)
            self.assertEqual(by_request_unavailable.json()["error"], "usage_db_not_configured")


class UsageEventByRequestScopeTests(ReadRoutesTestBase):
    async def test_by_request_respects_data_scope(self):
        scoped = {
            "unrestricted": False,
            "org_ids": ["org-a"],
            "projects": None,
            "role": "org_member",
            "admin_org_ids": ["org-a"],
        }
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scoped):
            own = await self.client.get("/api/usage/events/by-request/req-1")
            self.assertEqual(own.status_code, 200, own.text)
            self.assertEqual(own.json()["event"]["request_id"], "req-1")
            other = await self.client.get("/api/usage/events/by-request/req-2")
            self.assertEqual(other.status_code, 200, other.text)
            self.assertIsNone(other.json()["event"], "范围外的组织事件不可见")
            scoped_rejected = await self.client.get("/api/usage/events/by-request/req-rejected-1")
            self.assertEqual(scoped_rejected.status_code, 200, scoped_rejected.text)
            self.assertIsNone(scoped_rejected.json()["rejected"], "受限数据范围不返回无组织归属的被拒记录")

        invalid_scope = {"unrestricted": False, "invalid": True, "org_ids": []}
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=invalid_scope):
            none = await self.client.get("/api/usage/events/by-request/req-1")
            self.assertEqual(none.status_code, 200, none.text)
            self.assertIsNone(none.json()["event"])


class PricingRoutesTests(ReadRoutesTestBase):
    async def test_pricing_catalog_routes_empty_catalog(self):
        for path in (
            "/api/prices", "/api/pricing/rules", "/api/pricing/fees",
            "/api/pricing/credit-packs", "/api/pricing/ledger", "/api/pricing/plans",
            "/api/pricing/holdings", "/api/subscriptions", "/api/costs/periods",
        ):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
            self.assertIn("sampled_at", response.json())

        self.assertEqual((await self.client.get("/api/pricing/rules?limit=0")).status_code, 422)
        self.assertEqual((await self.client.get("/api/pricing/rules?limit=999")).status_code, 422)
        self.assertEqual((await self.client.get("/api/pricing/rules/r1")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/rules/r1/versions")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/rules/r1?version=0")).status_code, 422)
        self.assertEqual((await self.client.get("/api/pricing/fees/f1")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/fees/f1/versions")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/credit-packs/c1")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/credit-packs/c1/versions")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/plans/p1")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/plans/p1/versions")).status_code, 404)
        self.assertEqual((await self.client.get("/api/pricing/holdings/h1")).status_code, 404)
        self.assertEqual((await self.client.get("/api/subscriptions/s1")).status_code, 404)
        self.assertEqual((await self.client.get("/api/subscriptions?s=bad")).status_code, 200)

        drafts = await self.client.get("/api/pricing/official-drafts")
        self.assertEqual(drafts.status_code, 422, drafts.text)
        self.assertEqual(drafts.json()["error"], "invalid_draft_query")
        templates = await self.client.get("/api/pricing/subscription-templates")
        self.assertEqual(templates.status_code, 200, templates.text)

    async def test_subscription_and_cost_routes_validation(self):
        verify_bad = await self.client.post("/api/subscriptions/verify-key", content="not json")
        self.assertEqual(verify_bad.status_code, 422)
        verify_missing = await self.client.post("/api/subscriptions/verify-key", json={})
        self.assertEqual(verify_missing.status_code, 422)
        self.assertEqual(verify_missing.json()["error"], "template_id_required")

        self.assertEqual((await self.client.get("/api/subscriptions?limit=0")).status_code, 422)
        self.assertEqual((await self.client.get("/api/subscriptions?state=bad")).status_code, 422)

        self.assertEqual((await self.client.get("/api/costs/subscription-bills")).status_code, 422)
        self.assertEqual((await self.client.get("/api/costs/allocation")).status_code, 422)
        bad_group = await self.client.get("/api/costs/allocation?period=2026-12&group_by=region")
        self.assertEqual(bad_group.status_code, 422)
        bad_json = await self.client.post("/api/costs/allocation/run", content="not json")
        self.assertEqual(bad_json.status_code, 422)

        simulate_bad = await self.client.post("/api/pricing/simulate", content="not json")
        self.assertEqual(simulate_bad.status_code, 422)
        simulate_missing = await self.client.post("/api/pricing/simulate", json={})
        self.assertGreaterEqual(simulate_missing.status_code, 400)

    async def test_prices_with_row_and_state(self):
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO model_prices(id, version, provider_id, model, native_format, currency, "
            "input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros, "
            "effective_from, effective_to, note, created_at, change_id) "
            "VALUES('deepseek-v4', 1, 'deepseek', 'deepseek-v4', 'openai_chat', 'USD', "
            "1000000, 2000000, 500000, NULL, '2026-01-01T00:00:00Z', NULL, '', "
            "'2026-12-01T00:00:00Z', 'c-1')"
        )
        conn.commit()
        conn.close()
        response = await self.client.get("/api/prices")
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["prices"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "deepseek-v4")
        self.assertIn(rows[0]["state"], ("active", "expired", "scheduled"))


class SystemAndInventoryRoutesTests(ReadRoutesTestBase):
    async def test_changes_merges_sources_and_filters(self):
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO pricing_changes(change_id, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) "
            "VALUES ('c-price-1','2026-12-18T11:00:00Z','root','127.0.0.1','调价','[{\"op\":\"price.publish\"}]','applied','price','c2','价格变更','[]')"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO admin_auth_events(event, ts, actor_id, target_account_id, login_name, source_ip, method, result, detail) "
            "VALUES ('role_changed','2026-12-18T12:00:00Z','acc-1','acc-2','bob','127.0.0.1','role','success','{}')"
        )
        conn.commit()
        conn.close()

        response = await self.client.get("/api/changes?limit=10")
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["changes"]
        sources = {row["source"] for row in rows}
        self.assertIn("admin_changes", sources)
        self.assertIn("pricing_changes", sources)
        self.assertIn("admin_auth_events", sources)
        self.assertEqual(rows, sorted(rows, key=lambda r: str(r.get("ts") or ""), reverse=True))

        price_only = await self.client.get("/api/changes?category=price")
        self.assertEqual(price_only.status_code, 200)
        self.assertTrue(all(row["category"] == "price" for row in price_only.json()["changes"]))
        self.assertTrue(any(row["change_id"] == "c-price-1" for row in price_only.json()["changes"]))
        config_only = await self.client.get("/api/changes?category=config")
        self.assertTrue(all(row["category"] == "config" for row in config_only.json()["changes"]))
        self.assertTrue(any(row["change_id"] == "c-config-1" for row in config_only.json()["changes"]))
        invalid = await self.client.get("/api/changes?category=unknown")
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error"], "invalid_category")

    async def test_changes_legacy_registry_schema(self):
        legacy = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(legacy)
        conn.executescript(
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, "
            "source_ip TEXT, reason TEXT, result TEXT, ops_json TEXT);"
            "INSERT INTO admin_changes VALUES ('c-old','2026-01-01T00:00:00Z','root','127.0.0.1','老库','applied','[]');"
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "REGISTRY_DB", str(legacy)), mock.patch.object(main, "ADMIN_DB", ""):
            response = await self.client.get("/api/changes")
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["changes"]
        self.assertEqual(rows[0]["change_id"], "c-old")
        self.assertEqual(rows[0]["category"], "config")
        self.assertEqual(rows[0]["ops"], [])

    async def test_system_config_backups_and_timezone(self):
        config = await self.client.get("/api/system/config")
        self.assertEqual(config.status_code, 200, config.text)
        body = config.json()
        self.assertTrue(body["gateway_admin_token_configured"])
        self.assertEqual(body["backup_dirs"], [])
        self.assertIn("session_idle_ttl_seconds", body)
        self.assertEqual(body["gateway_public_url"], main.GATEWAY_PUBLIC_URL)
        with mock.patch.object(main, "GATEWAY_PUBLIC_URL", "https://gw.example.com"):
            overridden = await self.client.get("/api/system/config")
        self.assertEqual(overridden.status_code, 200, overridden.text)
        self.assertEqual(overridden.json()["gateway_public_url"], "https://gw.example.com")

        backups = await self.client.get("/api/system/backups")
        self.assertEqual(backups.status_code, 200, backups.text)
        self.assertIn("bundles", backups.json())

        no_bin = await self.client.post("/api/system/backups")
        self.assertEqual(no_bin.status_code, 503)
        self.assertEqual(no_bin.json()["error"], "apply_binary_not_configured")

        timezone_response = await self.client.get("/api/system/usage-timezone")
        self.assertEqual(timezone_response.status_code, 200, timezone_response.text)
        zone = timezone_response.json()
        self.assertEqual(zone["key"], "usage.day_offset")
        self.assertEqual(zone["value"], "+08:00")
        self.assertEqual(zone["offset_minutes"], 480)
        self.assertEqual(zone["stored_offset_minutes"], 480)
        self.assertFalse(zone["rebuild_required"])
        self.assertIs(zone["rebuilding"], False)

    async def test_system_usage_health_and_degraded_modes(self):
        conn = sqlite3.connect(self.usage)
        conn.execute(
            "INSERT OR REPLACE INTO usage_meta(key, value) VALUES ('rebuilt_at', '2026-12-21T10:00:00Z')"
        )
        conn.commit()
        conn.close()

        gateway_body = {
            "sink": "sqlite",
            "queue": {
                "capacity": 1024,
                "queued": 2,
                "dropped": 3,
                "dropped_closed": 1,
                "missing_model": 4,
                "attribution_discards": 5,
                "secret": "should-be-dropped",
            },
            "write": {"count": 8, "failed": 1, "last_ms": 2, "max_ms": 9, "extra": "x"},
        }

        def ok_handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "http://127.0.0.1:18080/admin/usage-health")
            self.assertEqual(request.headers.get("authorization"), "Bearer gw-admin-token")
            return httpx.Response(200, json=gateway_body)

        with mock.patch.object(
            main,
            "_gateway_client",
            side_effect=lambda timeout=5.0: httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)),
        ):
            response = await self.client.get("/api/system/usage-health")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["gateway"]["ok"])
        self.assertEqual(data["gateway"]["sink"], "sqlite")
        self.assertEqual(data["gateway"]["queue"]["capacity"], 1024)
        self.assertEqual(data["gateway"]["queue"]["queued"], 2)
        self.assertEqual(data["gateway"]["queue"]["dropped"], 3)
        self.assertEqual(data["gateway"]["queue"]["dropped_closed"], 1)
        self.assertEqual(data["gateway"]["queue"]["missing_model"], 4)
        self.assertEqual(data["gateway"]["queue"]["attribution_discards"], 5)
        self.assertNotIn("secret", data["gateway"]["queue"])
        self.assertEqual(data["gateway"]["write"]["count"], 8)
        self.assertEqual(data["gateway"]["write"]["failed"], 1)
        self.assertEqual(data["gateway"]["write"]["max_ms"], 9)
        self.assertNotIn("extra", data["gateway"]["write"])
        usage = data["usage_db"]
        self.assertTrue(usage["configured"])
        self.assertGreater(usage["size_bytes"], 0)
        self.assertEqual(usage["last_rebuilt_at"], "2026-12-21T10:00:00Z")
        self.assertEqual(usage["stored_offset_minutes"], 480)
        self.assertEqual(usage["stored_label"], "UTC+08:00")
        self.assertNotIn("path", usage)

        def boom(timeout=5.0):
            raise httpx.ConnectError("connect failed")

        with mock.patch.object(main, "_gateway_client", side_effect=boom):
            degraded = await self.client.get("/api/system/usage-health")
        self.assertEqual(degraded.status_code, 200, degraded.text)
        self.assertFalse(degraded.json()["gateway"]["ok"])
        self.assertEqual(degraded.json()["gateway"]["kind"], "unreachable")
        self.assertTrue(degraded.json()["usage_db"]["configured"])

        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            disabled = await self.client.get("/api/system/usage-health")
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["gateway"]["ok"])
        self.assertEqual(disabled.json()["gateway"]["kind"], "disabled")

    async def test_inventory_gateway_and_provider_routes(self):
        endpoints = await self.client.get("/api/endpoints")
        self.assertEqual(endpoints.status_code, 200, endpoints.text)
        self.assertEqual(endpoints.json()["endpoints"][0]["id"], "e1")
        providers = await self.client.get("/api/providers")
        self.assertEqual(providers.status_code, 200, providers.text)
        self.assertEqual(providers.json()["providers"][0]["id"], "deepseek")
        playground_models = await self.client.get("/api/playground/models")
        self.assertEqual(playground_models.status_code, 200, playground_models.text)
        models = playground_models.json()["models"]
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["model_name"], "deepseek-v4")
        self.assertEqual(models[0]["native_formats"], ["openai_chat"])
        self.assertEqual(models[0]["effort_levels"], ["low", "high"])
        self.assertEqual(models[0]["effort_default"], "high")
        self.assertEqual(models[0]["max_output_tokens"], 8192)
        probe_bad = await self.client.post("/api/endpoints/BAD%20ID/probe")
        self.assertEqual(probe_bad.status_code, 422)

        health = await self.client.get("/api/health")
        self.assertEqual(health.status_code, 200, health.text)
        self.assertTrue(health.json()["ok"])
        self.assertIn("admin_db_ready", health.json())

        for path in (
            "/api/gateway/status", "/api/gateway/version", "/api/gateway/schema",
            "/api/gateway/config", "/api/presets", "/api/gateway/circuits",
            "/api/gateway/routes",
        ):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
        self.assertTrue(any(call[1].startswith("/admin/routes") for call in self.forward_calls))
        bad_model = await self.client.get("/api/gateway/routes?model=bad%20model")
        self.assertEqual(bad_model.status_code, 422)

        reloaded = await self.client.post(
            "/api/gateway/reload",
            headers=await confirm_headers(self.client, "reload", "gateway", {}),
        )
        self.assertEqual(reloaded.status_code, 200, reloaded.text)
        self.assertTrue(self.reloads)
        self.assertEqual(self.reloads[-1][3], self.ctx["account_id"])

        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            no_token = await self.client.post("/api/provider-models", json={"preset_id": "deepseek"})
            self.assertEqual(no_token.status_code, 503)
            self.assertEqual(no_token.json()["error"], "admin_token_not_configured")
        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"):
            bad_json = await self.client.post("/api/provider-models", content="not json")
            self.assertEqual(bad_json.status_code, 400)
            missing_preset = await self.client.post("/api/provider-models", json={})
            self.assertEqual(missing_preset.status_code, 400)
            self.assertEqual(missing_preset.json()["error"], "preset_required")

    async def test_endpoints_exposes_mcp_bridge_boolean_and_missing_column_defaults_false(self):
        with_column = Path(self.tmp.name) / "registry-bridge.db"
        conn = sqlite3.connect(with_column)
        conn.executescript(
            """
            CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER,
                enabled INTEGER, model_version TEXT, context_window INTEGER,
                max_output_tokens INTEGER, mcp_bridge_enabled INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO providers VALUES ('p1','P','DEEPSEEK_API_KEY',1);
            INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, mcp_bridge_enabled)
                VALUES ('e-on','p1','m','openai_chat','m','https://api.example.com','chat',1,1,1);
            INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, mcp_bridge_enabled)
                VALUES ('e-off','p1','m','openai_chat','m','https://api.example.com','chat',1,1,0);
            """
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "REGISTRY_DB", str(with_column)):
            response = await self.client.get("/api/endpoints")
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row["id"]: row for row in response.json()["endpoints"]}
        self.assertIs(rows["e-on"]["mcp_bridge_enabled"], True)
        self.assertIs(rows["e-off"]["mcp_bridge_enabled"], False)

        legacy = await self.client.get("/api/endpoints")
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertTrue(legacy.json()["endpoints"])
        for row in legacy.json()["endpoints"]:
            self.assertIn("mcp_bridge_enabled", row)
            self.assertIs(row["mcp_bridge_enabled"], False)

    async def test_playground_preflight_route_and_quotas(self):
        secret_hash = hashlib.sha256(b"sk-playground-secret").hexdigest()
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE virtual_keys SET key_hash = ? WHERE id = 'k1'", (secret_hash,))
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "CREATE TABLE quota_policies (scope_kind TEXT, scope_id TEXT, period TEXT, "
            "max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, "
            "tpm INTEGER, concurrency INTEGER, limit_mode TEXT, overage_action TEXT, reason TEXT, "
            "updated_by TEXT, updated_at TEXT, PRIMARY KEY (scope_kind, scope_id))"
        )
        conn.execute(
            "INSERT INTO quota_policies VALUES ('key','k1','month',NULL,1000,10,NULL,NULL,NULL,'hard','reject','','','')"
        )
        conn.execute(
            "INSERT INTO quota_policies VALUES ('org','org-a','month',NULL,NULL,50,NULL,NULL,NULL,'hard','reject','','','')"
        )
        conn.execute(
            "INSERT INTO quota_policies VALUES ('key','k2','month',NULL,NULL,1,NULL,NULL,NULL,'hard','reject','','','')"
        )
        conn.commit()
        conn.close()

        captured = []
        def handler(request: httpx.Request) -> httpx.Response:
            captured.append((str(request.url), json.loads(request.content.decode())))
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-v4",
                    "entry_format": "openai_chat",
                    "selected_endpoint_id": "e1",
                    "reason": "highest_priority",
                    "visible": True,
                    "candidates": [{"endpoint_id": "e1", "selected": True}],
                },
            )

        def fake_client(timeout=10.0):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(main, "_gateway_client", side_effect=fake_client):
            bad_hash = await self.client.post(
                "/api/playground/preflight",
                json={"key_hash": "not-a-hash", "model": "deepseek-v4"},
            )
            self.assertEqual(bad_hash.status_code, 422)
            bad_model = await self.client.post("/api/playground/preflight", json={"model": " "})
            self.assertEqual(bad_model.status_code, 422)
            ok = await self.client.post(
                "/api/playground/preflight",
                json={"key_hash": secret_hash, "model": "deepseek-v4", "entry_format": "openai_chat"},
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            data = ok.json()
            self.assertTrue(data["key"]["matched"])
            self.assertEqual(data["key"]["id"], "k1")
            self.assertEqual(data["route"]["selected_endpoint_id"], "e1")
            self.assertIsNone(data["route_error"])
            scopes = {(item["scope_kind"], item["scope_id"]) for item in data["quotas"]}
            self.assertEqual(scopes, {("key", "k1"), ("org", "org-a")})
            key_quota = next(item for item in data["quotas"] if item["scope_kind"] == "key")
            self.assertEqual(key_quota["remaining"]["requests"], 7)
            self.assertEqual(captured[0][0], "http://127.0.0.1:18080/admin/route-preview")
            self.assertEqual(captured[0][1]["org_id"], "org-a")
            self.assertEqual(captured[0][1]["model"], "deepseek-v4")
            self.assertEqual(captured[0][1]["entry_format"], "openai_chat")

            unknown = await self.client.post(
                "/api/playground/preflight",
                json={"key_hash": "0" * 64, "model": "deepseek-v4"},
            )
            self.assertEqual(unknown.status_code, 200, unknown.text)
            self.assertFalse(unknown.json()["key"]["matched"])
            self.assertEqual(unknown.json()["quotas"], [])
            self.assertNotIn("org_id", captured[1][1])

        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            no_token = await self.client.post(
                "/api/playground/preflight",
                json={"key_hash": secret_hash, "model": "deepseek-v4"},
            )
            self.assertEqual(no_token.status_code, 200, no_token.text)
            self.assertIsNone(no_token.json()["route"])
            self.assertEqual(no_token.json()["route_error"], "admin_token_not_configured")

    async def test_playground_models_respects_publish_and_org_visibility(self):
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE model_groups (
                id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER,
                default_context_window INTEGER, default_max_output_tokens INTEGER,
                sort_strategy TEXT, sort_order INTEGER
            );
            CREATE TABLE model_group_visibility (model_group_id TEXT, org_id TEXT);
            INSERT INTO model_groups VALUES ('deepseek-v4','DeepSeek V4','',0,64000,8192,'priority',1);
            """
        )
        conn.commit(); conn.close()
        self.ctx["account_id"] = "sub-a"
        with mock.patch.object(main, "_role_of", return_value="org_admin"):
            unpublished = await self.client.get("/api/playground/models")
            self.assertEqual(unpublished.status_code, 200, unpublished.text)
            self.assertEqual(unpublished.json()["models"], [])

            conn = sqlite3.connect(self.registry)
            conn.execute("UPDATE model_groups SET published=1 WHERE id='deepseek-v4'")
            conn.execute("INSERT INTO model_group_visibility VALUES ('deepseek-v4','org-b')")
            conn.commit(); conn.close()
            other_org = await self.client.get("/api/playground/models")
            self.assertEqual(other_org.status_code, 200, other_org.text)
            self.assertEqual(other_org.json()["models"], [])

            conn = sqlite3.connect(self.registry)
            conn.execute("DELETE FROM model_group_visibility")
            conn.execute("INSERT INTO model_group_visibility VALUES ('deepseek-v4','org-a')")
            conn.commit(); conn.close()
            own_org = await self.client.get("/api/playground/models")
            self.assertEqual(own_org.status_code, 200, own_org.text)
            self.assertEqual([m["model_name"] for m in own_org.json()["models"]], ["deepseek-v4"])
