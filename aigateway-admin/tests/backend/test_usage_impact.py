"""变更影响面估算单测（server/usage/impact.py）：模型/组织/主体/密钥四类影响面。"""

from __future__ import annotations

import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import server.main as main
from server.usage import impact
from server.usage import summary as usage_summary

def _today() -> str:
    """按调用时刻取当前 UTC 日期，避免模块加载时固化日期随跨日漂移。"""
    return datetime.now(timezone.utc).date().isoformat()
USAGE_DAILY_SQL = """CREATE TABLE usage_daily (
    day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL,
    project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
    model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL,
    status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
    rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
    PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
)"""


class ImpactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
            "INSERT INTO endpoints VALUES ('e2','deepseek','m-beta',0);"
            "INSERT INTO endpoints VALUES ('e3','other','m-gamma',1);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, enabled INTEGER, PRIMARY KEY (user_id, organization_id));"
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, enabled INTEGER);"
            "CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, enabled INTEGER, PRIMARY KEY (team_id, user_id));"
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, enabled INTEGER);"
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, enabled INTEGER, kill_switch INTEGER DEFAULT 0);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER, expires_at TEXT, key_prefix TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER DEFAULT 0);"
            "INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');"
            "INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部');"
            "INSERT INTO users VALUES ('sub-1','t1',1,'active');"
            "INSERT INTO users VALUES ('sub-2','t1',1,'active');"
            "INSERT INTO organization_memberships VALUES ('sub-1','org-a',1);"
            "INSERT INTO organization_memberships VALUES ('sub-2','org-a',1);"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id) VALUES ('k1','t1','h1',1,NULL,'agw-one','sub-1','org-a');"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id) VALUES ('k2','t1','h2',1,NULL,'agw-two','sub-1','org-a');"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id) VALUES ('k3','t1','h3',0,NULL,'agw-three','sub-2','org-a');"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.execute(USAGE_DAILY_SQL)
        conn.execute("CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO usage_meta VALUES ('day_offset_minutes', '0')")
        today = _today()
        conn.executemany(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (today, "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "e1",
                 200, 5, 0, 0, 50, 25, 0, 0, f"{today}T08:00:00Z"),
                (today, "org-b", "external", "", "", "k2", "m-beta", "deepseek", "e2",
                 200, 2, 0, 0, 20, 10, 0, 0, f"{today}T09:00:00Z"),
            ],
        )
        conn.commit()
        conn.close()

        self.patches = [
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_non_identity_ops_available_without_models(self):
        out = impact._estimate_impact({"changes": [{"op": "setting.upsert"}, {"op": "price.publish"}]})
        self.assertTrue(out["available"])
        self.assertEqual(out["model_groups"], [])
        self.assertEqual(out["organizations"], [])
        self.assertEqual(out["window_days"], 30)
        self.assertIn("timezone_offset_minutes", out)

    def test_endpoint_change_models_and_usage_orgs(self):
        report = {"changes": [{
            "op": "endpoint.upsert", "id": "e1",
            "before": {"model_name": "m-alpha"}, "after": {"model_name": "m-beta"},
        }]}
        out = impact._estimate_impact(report)
        self.assertTrue(out["available"])
        self.assertEqual(out["model_groups"], ["m-alpha", "m-beta"])
        self.assertEqual(out["calls"], 7)
        self.assertEqual(out["keys"], 2)
        orgs = {row["org_id"]: row for row in out["organizations"]}
        self.assertEqual(orgs["org-a"]["calls"], 5)
        self.assertEqual(orgs["org-b"]["calls"], 2)

    def test_provider_changes_lookup_registry_models(self):
        out = impact._estimate_impact({"changes": [{"op": "provider.upsert", "id": "deepseek", "before": {"id": "deepseek"}}]})
        self.assertTrue(out["available"])
        self.assertEqual(out["model_groups"], ["m-alpha", "m-beta"])
        out = impact._estimate_impact({"changes": [{"op": "provider.set_secret", "id": "other"}]})
        self.assertEqual(out["model_groups"], ["m-gamma"])
        self.assertTrue(out["available"])

    def test_registry_and_usage_unavailable(self):
        with mock.patch.object(main, "REGISTRY_DB", "/nonexistent/reg.db"):
            out = impact._estimate_impact({"changes": [{"op": "provider.set_secret", "id": "deepseek"}]})
        self.assertFalse(out["available"])
        self.assertEqual(out["reason"], "registry_unreadable")

        with mock.patch.object(main, "USAGE_DB", ""):
            out = impact._estimate_impact({"changes": [{"op": "endpoint.upsert", "before": {"model_name": "m-alpha"}, "after": {"model_name": "m-alpha"}}]})
        self.assertFalse(out["available"])
        self.assertEqual(out["reason"], "usage_db_not_configured")

        out = impact._estimate_impact({"changes": [{"op": "endpoint.disable", "id": "e1"}]})
        self.assertTrue(out["available"])
        self.assertEqual(out["model_groups"], [])
        self.assertEqual(out["organizations"], [])

    def test_org_impact_counts_and_missing_keys_store(self):
        out = impact._estimate_impact({"changes": [{"op": "org.disable", "id": "org-a"}]})
        self.assertTrue(out["available"])
        self.assertEqual(out["subjects"], 2)
        self.assertEqual(out["keys"], 3)
        self.assertEqual(out["enabled_keys"], 2)
        self.assertEqual(out["calls"], 5)
        self.assertEqual(out["organizations"], [{"org_id": "org-a"}])
        with mock.patch.object(main, "KEYS_DB", ""):
            out = impact._estimate_impact({"changes": [{"op": "org.disable", "id": "org-a"}]})
        self.assertEqual(out["reason"], "keys_store_not_configured")

    def test_identity_ops_are_model_neutral_without_usage_db(self):
        with mock.patch.object(main, "USAGE_DB", ""):
            for op, id_ in (
                ("user.upsert", "sub-2"),
                ("team.upsert", "t1"),
                ("project.upsert", "p1"),
                ("agent.upsert", "a1"),
                ("team.member.upsert", "t1"),
            ):
                with self.subTest(op=op):
                    out = impact._estimate_impact({"changes": [{"op": op, "id": id_}]})
                    self.assertTrue(out["available"])
                    self.assertEqual(out["model_groups"], [])
                    self.assertEqual(out["organizations"], [])
                    self.assertIsNone(out["reason"])

    def test_org_member_impact_parses_organization_id(self):
        for op, change in (
            ("org.member.upsert", {
                "op": "org.member.upsert", "id": "sub-1@org-a",
                "after": {"user_id": "sub-1", "organization_id": "org-a"},
            }),
            ("org.member.remove", {"op": "org.member.remove", "id": "sub-2@org-a"}),
        ):
            with self.subTest(op=op):
                out = impact._estimate_impact({"changes": [change]})
                self.assertTrue(out["available"])
                self.assertEqual(out["model_groups"], [])
                self.assertEqual(out["organizations"], [{"org_id": "org-a"}])
                self.assertEqual(out["subjects"], 2)
                self.assertEqual(out["keys"], 3)

    def test_key_impact_orgs_and_calls(self):
        report = {"changes": [{
            "op": "key.create", "id": "k1", "after": {"organization_id": "org-a", "enabled": True, "key_prefix": "agw-one"},
        }, {
            "op": "key.revoke", "id": "k2", "before": {"organization_id": "org-a", "enabled": True, "key_prefix": "agw-two"},
        }]}
        out = impact._estimate_impact(report)
        self.assertTrue(out["available"])
        self.assertEqual(out["keys"], 2)
        self.assertEqual(out["calls"], 7)
        self.assertEqual(out["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(out["key_ops"][0]["op"], "key.create")
        self.assertEqual(out["key_ops"][1]["key_prefix"], "agw-two")

    def test_recent_calls_fallbacks_and_id_helpers(self):
        with mock.patch.object(main, "USAGE_DB", ""):
            self.assertIsNone(impact._org_recent_calls(["org-a"]))
            self.assertIsNone(impact._key_recent_calls(["k1"]))
        with mock.patch.object(main, "USAGE_DB", str(self.usage)), mock.patch.object(
            main, "impact_org_calls_daily", side_effect=usage_summary.UsageSummaryError("broken")
        ):
            self.assertIsNone(impact._org_recent_calls(["org-a"]))
        with mock.patch.object(main, "USAGE_DB", str(self.usage)), mock.patch.object(
            main, "impact_key_calls_daily", side_effect=usage_summary.UsageSummaryError("broken")
        ):
            self.assertIsNone(impact._key_recent_calls(["k1"]))
        report = {"changes": [
            {"op": "key.revoke", "id": "k2"}, {"op": "key.revoke", "id": "k1"},
            {"op": "key.revoke", "id": "k2"}, {"op": "org.disable", "id": "org-b"},
            {"op": "subject.upsert", "id": "sub-2"}, {"op": "noop"},
        ]}
        self.assertEqual(impact._key_ids(report), ["k1", "k2"])
        self.assertEqual(impact._org_ids(report), ["org-b"])
        self.assertEqual(impact._changed_ids(report, "missing."), [])

    def test_affected_models_ignores_unknown_ops(self):
        models, ok = impact._affected_models({"changes": [{"op": "noop", "id": "x"}]})
        self.assertEqual(models, [])
        self.assertTrue(ok)
        models, ok = impact._affected_models({"changes": [{"op": "provider.disable", "before": {"id": "deepseek"}}]})
        self.assertEqual(models, ["m-alpha", "m-beta"])
        self.assertTrue(ok)
