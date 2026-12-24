"""V1.2 管理面后端测试：管理库 v7、告警与通知、配置治理、账号绑定、找回密码。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

from server.system import alerts as alerts
from server.auth import bindings as bindings
from server.system import catalog_governance as catalog_governance
from server.core import v12_schema as v12_schema
from server.auth.store import (
    AuthStore,
    SCHEMA_VERSION,
    hash_password,
    utc_iso,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(delta_seconds: int = 0) -> str:
    return (_now() + timedelta(seconds=delta_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


class BaseFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.admin_db = str(self.dir / "admin.db")
        self.store = AuthStore(self.admin_db)
        self.store.initialize()

    def tearDown(self) -> None:
        self.tmp.cleanup()


class SchemaV7Tests(BaseFixture):
    def test_fresh_admin_db_is_v11_with_v12_tables(self) -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(SCHEMA_VERSION, 15)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in v12_schema.V12_REQUIRED_TABLES:
                self.assertIn(table, tables)
        finally:
            conn.close()

    def test_v6_database_migrates_to_v11_idempotently(self) -> None:
        path = str(self.dir / "v6.db")
        store = AuthStore(path)
        store.initialize()
        # 模拟 v6：删掉 v7 表并回退版本号，再初始化应重建
        conn = sqlite3.connect(path)
        try:
            for table in v12_schema.V12_REQUIRED_TABLES:
                conn.execute(f"DROP TABLE {table}")
            conn.execute("PRAGMA user_version=6")
            conn.commit()
        finally:
            conn.close()
        AuthStore(path).initialize()
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in v12_schema.V12_REQUIRED_TABLES:
                self.assertIn(table, tables)
        finally:
            conn.close()


class _Hook(BaseHTTPRequestHandler):
    received: list[dict] = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        try:
            _Hook.received.append(json.loads(body.decode("utf-8")))
        except ValueError:
            _Hook.received.append({"raw": body.decode("utf-8", "replace")})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):  # noqa: D401
        return


class AlertTests(BaseFixture):
    def _fake_main(self, *, registry="", keys="", usage=""):
        return SimpleNamespace(
            ADMIN_DB=self.admin_db,
            REGISTRY_DB=registry,
            KEYS_DB=keys,
            USAGE_DB=usage,
            GATEWAY_ADMIN_TOKEN="",
            GATEWAY_BASE_URL="http://127.0.0.1:9",
        )

    def test_channel_validation_rejects_plaintext_url_and_accepts_env_ref(self) -> None:
        bad = {"id": "hook", "kind": "webhook", "name": "hook", "config": {"url": "https://example.com/secret"}}
        self.assertIn("url_ref", alerts.validate_channel_payload(bad) or "")
        good = {"id": "hook", "kind": "webhook", "name": "hook", "config": {"url_ref": "AGW_NOTIFY_TEST_URL"}}
        self.assertIsNone(alerts.validate_channel_payload(good))
        email_bad = {"id": "mail", "kind": "email", "name": "mail", "config": {"host": "smtp.test", "from": "a@b.c", "password": "plain"}}
        self.assertIsNotNone(alerts.validate_channel_payload(email_bad))
        email_ok = {
            "id": "mail", "kind": "email", "name": "mail",
            "config": {"host": "smtp.test", "port": 465, "from": "a@b.c", "password_ref": "AGW_SMTP_PASS", "to": ["ops@b.c"]},
        }
        self.assertIsNone(alerts.validate_channel_payload(email_ok))

    def test_rule_validation_checks_channel_refs_and_thresholds(self) -> None:
        rule = {"id": "r1", "kind": "quota_threshold", "name": "配额", "config": {"thresholds": [50, 80]}, "channel_ids": ["missing"]}
        self.assertIn("通知渠道不存在", alerts.validate_rule_payload(rule, set()) or "")
        rule["channel_ids"] = ["hook"]
        self.assertIsNone(alerts.validate_rule_payload(rule, {"hook"}))
        rule["config"] = {"thresholds": [0]}
        self.assertIn("thresholds", alerts.validate_rule_payload(rule, {"hook"}) or "")

    def test_quota_threshold_evaluation_dispatches_and_dedupes_and_goes_silent(self) -> None:
        registry = str(self.dir / "reg.db")
        conn = sqlite3.connect(registry)
        conn.execute(
            "CREATE TABLE quota_policies (scope_kind TEXT, scope_id TEXT, period TEXT, max_amount_micros INTEGER, "
            "max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, "
            "limit_mode TEXT, overage_action TEXT, reason TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (scope_kind, scope_id))"
        )
        conn.execute(
            "INSERT INTO quota_policies VALUES ('org','o1','month',NULL,NULL,10,NULL,NULL,NULL,'hard','reject','', '', '')"
        )
        conn.commit()
        conn.close()
        keys = str(self.dir / "keys.db")
        conn = sqlite3.connect(keys)
        conn.execute("CREATE TABLE organizations (id TEXT PRIMARY KEY, enabled INTEGER, contact_email TEXT, name TEXT)")
        conn.execute("INSERT INTO organizations VALUES ('o1',1,'owner@example.com','Org One')")
        conn.commit()
        conn.close()
        usage = str(self.dir / "usage.db")
        conn = sqlite3.connect(usage)
        conn.execute(
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, "
            "virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, "
            "failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, "
            "not_captured INTEGER, last_ts TEXT)"
        )
        today = _now().strftime("%Y-%m-%d")
        conn.execute("INSERT INTO usage_daily VALUES (?, 'o1','internal','p','a','k','m','prov','ep',200,9,0,0,100,50,0,0,?)", (today, _iso()))
        conn.commit()
        conn.close()

        server = HTTPServer(("127.0.0.1", 0), _Hook)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        _Hook.received = []
        os.environ["AGW_NOTIFY_TEST_URL"] = f"http://127.0.0.1:{server.server_port}/hook"
        try:
            ac = sqlite3.connect(self.admin_db, isolation_level=None)
            ac.execute(
                "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
                "VALUES ('hook','webhook','hook',? ,1,'t',?,?)",
                (json.dumps({"url_ref": "AGW_NOTIFY_TEST_URL"}), _iso(), _iso()),
            )
            ac.execute(
                "UPDATE alert_rules SET channel_ids_json=? WHERE id='quota-default'",
                (json.dumps(["hook"]),),
            )
            ac.close()
            main = self._fake_main(registry=registry, keys=keys, usage=usage)
            with unittest.mock.patch.object(alerts, "_main", return_value=main):
                result = alerts.evaluate_all(main)
            self.assertTrue(any(event["kind"] == "quota_threshold" for event in result["created"]))
            self.assertTrue(
                any(
                    item.get("kind") == "quota_threshold" and item.get("severity") == "warning"
                    for item in _Hook.received
                )
            )
            conn = sqlite3.connect(self.admin_db)
            conn.row_factory = sqlite3.Row
            event = conn.execute(
                "SELECT * FROM alert_events WHERE kind='quota_threshold' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(event)
            detail = json.loads(event["detail_json"])
            self.assertIn("owner@example.com", detail.get("recipients") or [])
            self.assertEqual(detail.get("used_percent"), 90.0)
            self.assertEqual(detail.get("threshold"), 80, "90% 应命中已到达的最高阈值 80，而非最低阈值 50")
            deliveries = conn.execute("SELECT ok, attempts FROM alert_deliveries WHERE event_id=?", (event["id"],)).fetchall()
            self.assertTrue(deliveries and all(row["ok"] == 1 for row in deliveries))
            # 去重：再评估不重复建事件
            with unittest.mock.patch.object(alerts, "_main", return_value=main):
                again = alerts.evaluate_all(main)
            self.assertFalse(any(ev.get("kind") == "quota_threshold" for ev in again["created"]))
            # 静默生效：新建事件但不再发通知
            count_before = len(_Hook.received)
            conn.execute("DELETE FROM alert_events")
            conn.execute(
                "INSERT INTO alert_silences (id, reason, starts_at, ends_at, kinds_json, created_by, created_at) "
                "VALUES ('sil_1','维护窗口',?,?,?,?,?)",
                (_iso(-60), _iso(3600), json.dumps(["quota_threshold"]), "t", _iso()),
            )
            conn.commit()
            conn.close()
            with unittest.mock.patch.object(alerts, "_main", return_value=main):
                silenced = alerts.evaluate_all(main)
            self.assertTrue(any(ev.get("kind") == "quota_threshold" for ev in silenced["created"]))
            self.assertEqual(len(_Hook.received), count_before, "静默窗口内不应继续发通知")
            conn = sqlite3.connect(self.admin_db)
            row = conn.execute("SELECT detail_json FROM alert_events WHERE kind='quota_threshold' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertTrue(json.loads(row[0]).get("silenced"))
            conn.close()
        finally:
            os.environ.pop("AGW_NOTIFY_TEST_URL", None)
            server.shutdown()
            server.server_close()

    def test_cost_anomaly_price_change_and_credential_expiry(self) -> None:
        # 管理库价格两版本
        conn = sqlite3.connect(self.admin_db)
        conn.execute("DELETE FROM model_prices")
        conn.execute("INSERT INTO model_prices VALUES ('p1',1,'prov','m1','anthropic_messages','USD',100,200,50,NULL,?,NULL,NULL,?,NULL)", (_iso(), _iso()))
        conn.execute("INSERT INTO model_prices VALUES ('p1',2,'prov','m1','anthropic_messages','USD',500,200,50,NULL,?,NULL,NULL,?,NULL)", (_iso(), _iso()))
        conn.execute("UPDATE alert_rules SET enabled=1 WHERE id='cost-default'")
        conn.commit()
        conn.close()
        keys = str(self.dir / "keys.db")
        conn = sqlite3.connect(keys)
        conn.execute("CREATE TABLE virtual_keys (id TEXT, enabled INTEGER, expires_at TEXT, key_prefix TEXT)")
        conn.execute("INSERT INTO virtual_keys VALUES ('vk_soon',1,?,'agw-t1-abcd')", (_iso(2 * 86400),))
        conn.execute("INSERT INTO virtual_keys VALUES ('vk_far',1,?,'agw-t1-zzzz')", (_iso(60 * 86400),))
        conn.commit()
        conn.close()
        registry = str(self.dir / "reg2.db")
        conn = sqlite3.connect(registry)
        conn.execute("CREATE TABLE providers (id TEXT PRIMARY KEY, enabled INTEGER)")
        conn.execute("CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT, ops_json TEXT)")
        conn.execute("INSERT INTO providers VALUES ('p1',1)")
        conn.execute("INSERT INTO admin_changes VALUES ('c1', ?, ?)", (_iso(-86400 * 200), json.dumps([{"op": "provider.set_secret", "id": "p1"}])))
        conn.commit()
        conn.close()
        main = self._fake_main(registry=registry, keys=keys)
        with unittest.mock.patch.object(alerts, "_main", return_value=main):
            result = alerts.evaluate_all(main)
        kinds = {ev["kind"] for ev in result["created"]}
        self.assertIn("cost_anomaly", kinds)
        self.assertIn("credential_expiry", kinds)
        titles = {ev["title"] for ev in result["created"]}
        self.assertTrue(any("单价异常" in title for title in titles), titles)
        self.assertTrue(any("密钥将在" in title for title in titles), titles)
        self.assertTrue(any("上游凭证需要轮换" in title for title in titles), titles)

    def test_upstream_failure_5xx_requires_consecutive_failures(self) -> None:
        usage = str(self.dir / "usage-5xx.db")
        conn = sqlite3.connect(usage)
        conn.execute(
            "CREATE TABLE usage_events (request_id TEXT, ts TEXT, provider TEXT, status_code INTEGER, ttft_ms INTEGER)"
        )
        # deepseek：最近 5 条全 5xx → 应触发；other：中间夹着 200 → 不算连续
        for i in range(5):
            conn.execute(
                "INSERT INTO usage_events VALUES (?, ?, 'deepseek', 500, NULL)",
                (f"d-{i}", _iso(-60 + i)),
            )
        mixed = [500, 500, 200, 500, 500]
        for i, code in enumerate(mixed):
            conn.execute(
                "INSERT INTO usage_events VALUES (?, ?, 'other', ?, NULL)",
                (f"o-{i}", _iso(-60 + i), code),
            )
        conn.commit()
        conn.close()
        main = self._fake_main(usage=usage)
        with unittest.mock.patch.object(alerts, "_main", return_value=main):
            result = alerts.evaluate_all(main)
        events = [
            ev for ev in result["created"]
            if ev["kind"] == "upstream_failure" and (ev.get("detail") or {}).get("metric") == "consecutive_5xx"
        ]
        self.assertEqual([ev["detail"]["provider"] for ev in events], ["deepseek"])
        self.assertEqual(events[0]["detail"]["count"], 5)

    def test_security_notification_uses_account_email_and_respects_silence(self) -> None:
        conn = sqlite3.connect(self.admin_db, isolation_level=None)
        conn.execute(
            "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
            "VALUES ('hook','webhook','hook',?,1,'t',?,?)",
            (json.dumps({"url_ref": "AGW_NOTIFY_TEST_URL"}), _iso(), _iso()),
        )
        conn.execute(
            "INSERT INTO admin_accounts (id, kind, login_name, display_name, status, created_at, email) "
            "VALUES ('u-sec','internal','u-sec','U','active',?,?)",
            (_iso(), "u-sec@example.com"),
        )
        conn.close()
        with unittest.mock.patch.object(alerts, "_dispatch_event") as dispatch:
            asyncio.run(alerts.notify_security_event(self.admin_db, "你的密码已修改", {"login_name": "u-sec"}, account_login="u-sec"))
        self.assertTrue(dispatch.called, "新建默认安全规则后应按启用渠道投递")
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM alert_events WHERE kind='security' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        detail = json.loads(row["detail_json"])
        self.assertIn("u-sec@example.com", detail.get("recipients") or [], "应把账号邮箱加入安全通知收件人")
        conn.execute(
            "INSERT INTO alert_silences (id, reason, starts_at, ends_at, kinds_json, created_by, created_at) "
            "VALUES ('sil_sec','维护窗口',?,?,?,?,?)",
            (_iso(-60), _iso(3600), json.dumps(["security"]), "t", _iso()),
        )
        conn.commit(); conn.close()
        with unittest.mock.patch.object(alerts, "_dispatch_event") as dispatch2:
            asyncio.run(alerts.notify_security_event(self.admin_db, "你的密码已修改", {"login_name": "u-sec"}, account_login="u-sec"))
        self.assertFalse(dispatch2.called, "安全事件命中静默窗口时不应投递")
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        row2 = conn.execute("SELECT * FROM alert_events WHERE kind='security' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertTrue(json.loads(row2["detail_json"]).get("silenced"))
        conn.close()

    def test_security_notification_event(self) -> None:
        conn = sqlite3.connect(self.admin_db, isolation_level=None)
        alerts._ensure_default_rules(conn)
        conn.execute(
            "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
            "VALUES ('hook','webhook','hook',?,1,'t',?,?)",
            (json.dumps({"url_ref": "AGW_NOTIFY_TEST_URL"}), _iso(), _iso()),
        )
        conn.execute("UPDATE alert_rules SET enabled=1, channel_ids_json=? WHERE id='security-default'", (json.dumps(["hook"]),))
        conn.close()
        asyncio.run(alerts.notify_security_event(self.admin_db, "你的密码已修改", {"login_name": "u@example.com"}, account_login="u@example.com"))
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM alert_events WHERE kind='security' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["title"], "你的密码已修改")
        conn.close()


class CatalogGovernanceTests(BaseFixture):
    def _build_dbs(self):
        registry = str(self.dir / "reg.db")
        keys = str(self.dir / "keys.db")
        usage = str(self.dir / "usage.db")
        conn = sqlite3.connect(registry)
        conn.execute("CREATE TABLE endpoints (id TEXT, provider_id TEXT, model_name TEXT, native_format TEXT, priority INTEGER, enabled INTEGER)")
        conn.execute("INSERT INTO endpoints VALUES ('e1','p1','m1','anthropic_messages',10,1)")
        conn.execute("CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT, sort_order INTEGER)")
        conn.execute("INSERT INTO model_groups VALUES ('m1','M1',NULL,1,NULL,NULL,'priority',NULL)")
        conn.execute("CREATE TABLE model_group_visibility (model_group_id TEXT, org_id TEXT, PRIMARY KEY (model_group_id, org_id))")
        conn.execute("INSERT INTO model_group_visibility VALUES ('m1','o1')")
        conn.execute("CREATE TABLE quota_policies (scope_kind TEXT, scope_id TEXT, period TEXT, max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT, overage_action TEXT, reason TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (scope_kind, scope_id))")
        conn.execute("INSERT INTO quota_policies VALUES ('org','o1','month',NULL,NULL,10,NULL,NULL,NULL,'hard','reject','', '', '')")
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(keys)
        conn.execute("CREATE TABLE organizations (id TEXT PRIMARY KEY, enabled INTEGER, name TEXT)")
        conn.execute("INSERT INTO organizations VALUES ('o1',1,'Org One')")
        conn.execute("CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER, PRIMARY KEY (kind,id))")
        conn.execute("INSERT INTO dictionary_entries VALUES ('application','app1','t1','A1',1)")
        conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, enabled INTEGER, team_id TEXT)")
        conn.execute("INSERT INTO projects VALUES ('proj1',1,NULL)")
        conn.execute("CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER)")
        conn.execute("INSERT INTO virtual_keys VALUES ('k1',1)")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(usage)
        conn.execute("CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT)")
        conn.execute("INSERT INTO usage_daily VALUES (?, 'o1','internal','','','k1','m1','p',  'ep',200,9,0,0,300,100,0,0,?)", (_now().strftime("%Y-%m-%d"), _iso()))
        conn.commit()
        conn.close()
        # admin model_prices 表用于范围估算
        conn = sqlite3.connect(self.admin_db)
        conn.execute("DELETE FROM model_prices")
        conn.execute("INSERT INTO model_prices VALUES ('p1',1,'','m1','','USD',1000000,2000000,0,NULL,?,NULL,NULL,?,NULL)", (_iso(), _iso()))
        conn.commit()
        conn.close()
        return registry, keys, usage

    def test_read_model_groups_and_quotas_usage(self) -> None:
        registry, keys, usage = self._build_dbs()
        groups = catalog_governance.read_model_groups(registry)
        self.assertEqual(groups[0]["id"], "m1")
        self.assertEqual(groups[0]["visibility_mode"], "selected")
        self.assertEqual(groups[0]["visible_orgs"], ["o1"])
        policies = catalog_governance.read_quotas(registry, self.admin_db, usage)
        self.assertEqual(policies[0]["usage"]["requests"], 9)
        self.assertEqual(policies[0]["usage"]["tokens"], 400)
        self.assertEqual(policies[0]["usage"]["spent_micros"], 500)
        self.assertEqual(policies[0]["used_percent"], 90.0)
        self.assertEqual(policies[0]["remaining"], {"requests": 1, "tokens": None, "spent_micros": None})
        self.assertEqual(policies[0]["over_by"], {"requests": 0, "tokens": 0, "spent_micros": 0})
        conn = sqlite3.connect(registry)
        conn.execute("UPDATE quota_policies SET max_requests = 5 WHERE scope_id = 'o1'")
        conn.commit()
        conn.close()
        over = catalog_governance.read_quotas(registry, self.admin_db, usage)[0]
        self.assertEqual(over["remaining"]["requests"], -4)
        self.assertEqual(over["over_by"]["requests"], 4)
        self.assertEqual(over["used_percent"], 180.0)

    def test_validate_v12_ops_checks_cross_db_references(self) -> None:
        registry, keys, usage = self._build_dbs()
        ok = catalog_governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "o1", "period": "month", "max_requests": 5}],
            registry_db=registry, keys_db=keys, admin_db=self.admin_db, usage_db=usage,
        )
        self.assertIsNone(ok)
        mixed = catalog_governance.validate_v12_ops(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "o1"}, {"op": "setting.upsert", "key": "usage.day_offset", "value": "UTC"}],
            registry_db=registry, keys_db=keys, admin_db=self.admin_db, usage_db=usage,
        )
        self.assertIn("单独成文档", mixed or "")
        bad_org = catalog_governance.validate_v12_ops(
            [{"op": "model_group.upsert", "id": "m1", "visibility_mode": "selected", "visible_orgs": ["nope"]}],
            registry_db=registry, keys_db=keys, admin_db=self.admin_db, usage_db=usage,
        )
        self.assertIn("可见组织不存在", bad_org or "")
        bad_model = catalog_governance.validate_v12_ops(
            [{"op": "key.set_allowed_models", "id": "k1", "allowed_models": ["nope"]}],
            registry_db=registry, keys_db=keys, admin_db=self.admin_db, usage_db=usage,
        )
        self.assertIn("可用模型不存在", bad_model or "")


class BindingTests(BaseFixture):
    def test_membership_scope_validation_and_filters(self) -> None:
        keys = str(self.dir / "keys.db")
        conn = sqlite3.connect(keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, enabled INTEGER, name TEXT);
            INSERT INTO organizations VALUES ('o1',1,'Org One');
            INSERT INTO organizations VALUES ('o2',0,'Org Off');
            CREATE TABLE organization_memberships (
                user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
            );
            INSERT INTO organization_memberships VALUES ('a1','o1','org_admin',1);
            INSERT INTO organization_memberships VALUES ('a1','o2','org_admin',1);
            """
        )
        conn.commit(); conn.close()
        main = SimpleNamespace(ADMIN_DB=self.admin_db, KEYS_DB=keys, _role_of=lambda account_id: "org_admin")
        scope = bindings.scope_for_ctx(main, {"account_id": "a1"})
        self.assertFalse(scope.get("unrestricted"))
        self.assertEqual(scope["org_ids"], ["o1"])
        self.assertTrue(bindings.can_see_org(scope, "o1"))
        self.assertFalse(bindings.can_see_org(scope, "o2"))
        self.assertTrue(bindings.can_see_project(scope, "p1"))
        self.assertEqual(bindings.scope_filters(scope), {"org": "o1"})

        conn = sqlite3.connect(keys)
        conn.execute("UPDATE organizations SET enabled=0 WHERE id='o1'")
        conn.commit(); conn.close()
        scope = bindings.scope_for_ctx(main, {"account_id": "a1"})
        self.assertTrue(scope.get("invalid"))
        self.assertEqual(bindings.scope_filters(scope), {"org": "__no_permission__"})
        # 未加入任何组织失败关闭
        empty = bindings.scope_for_ctx(main, {"account_id": "nobody"})
        self.assertTrue(empty.get("invalid"))
        self.assertEqual(bindings.scope_filters({"invalid": True}), {"org": "__no_permission__"})


class PasswordResetTests(BaseFixture):
    def _external_account(self, login: str = "ext@example.com") -> dict:
        account, inv = self.store.create_account(login, "external", "外部用户", created_by="admin", invite=True)
        self.store.accept_invite(inv["token"], "initial long pass 11")
        return self.store.get_account(account["id"])

    def test_reset_token_single_use_expiry_and_session_revocation(self) -> None:
        account = self._external_account()
        session = self.store.create_session(account["id"], "127.0.0.1", "ua")
        issued = self.store.issue_password_reset(account["id"], 600)
        info = self.store.get_password_reset_info(issued["token"])
        self.assertTrue(info["valid"])
        self.assertEqual(info["login_name"], "ext@example.com")
        updated = self.store.consume_password_reset(issued["token"], "brand new pass 22")
        self.assertEqual(updated["id"], account["id"])
        self.assertIsNone(self.store.authenticate_password("ext@example.com", "initial long pass 11"))
        self.assertIsNotNone(self.store.authenticate_password("ext@example.com", "brand new pass 22"))
        resolved = self.store.resolve_session(session["token"])
        self.assertTrue(resolved is None or resolved.get("revoked_at") is not None)
        again = self.store.get_password_reset_info(issued["token"])
        self.assertEqual((again["valid"], again["reason"]), (False, "used"))
        with self.assertRaises(Exception) as ctx:
            self.store.consume_password_reset(issued["token"], "another pass 33")
        self.assertEqual(getattr(ctx.exception, "code", ""), "reset_used")
        # 新签发的 token 过期后不可用
        expired = self.store.issue_password_reset(account["id"], -1)
        info = self.store.get_password_reset_info(expired["token"])
        self.assertEqual((info["valid"], info["reason"]), (False, "expired"))

    def test_internal_account_has_no_self_service_reset(self) -> None:
        account, _inv = self.store.create_account("internal1", "internal", "内部管理员", created_by="admin", invite=False)
        with self.assertRaises(Exception) as ctx:
            self.store.issue_password_reset(account["id"])
        self.assertEqual(getattr(ctx.exception, "code", ""), "reset_not_applicable")


if __name__ == "__main__":
    unittest.main()
