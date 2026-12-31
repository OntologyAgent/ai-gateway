"""V1.2 WP5A：跟踪管理接口、权限路由与 main.py 调度接线单测。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.tracking import api, store
from server.tracking import scheduler as tracking_scheduler
from tests.backend.confirm_fixture import require_confirm_token

PRICE_URL = "https://api-docs.deepseek.com/pricing/"
MODELS_URL = "https://api-docs.deepseek.com/models/"


def finding(**overrides):
    item = {
        "change_type": "price",
        "change_level": "warning",
        "logical_key": "price|deepseek|deepseek-v4",
        "title": "DeepSeek 输入价格变化",
        "logical_key_hint": "deepseek-v4",
        "summary": "输入单价从 0.30 调整到 0.25 美元。",
        "proposed_fields": {"id": "deepseek-v4", "input_price_micros": 250000},
        "effective_from": "2026-12-31T16:00:00Z",
        "effective_to": None,
        "confidence": 0.9,
        "requires_review": False,
        "target_op": "price.publish",
        "evidence": [{"excerpt": "deepseek-v4 $0.25", "url": PRICE_URL, "source_id": "pricing"}],
    }
    item.update(overrides)
    return item


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.result = {
            "ok": True, "run_id": "tr_fake", "status": "completed", "trigger": "manual",
            "provider_count": 1, "source_count": 1, "changed_count": 0, "failed_count": 0,
            "baseline_count": 0, "unchanged_count": 1, "analysis_mode": None,
            "proposals_created": 0, "proposals_merged": 0, "error_summary": None,
        }
        self.error = None

    def run_once(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return dict(self.result)


class TrackingApiTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        self.registry = Path(self.tmp.name) / "reg.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, enabled INTEGER NOT NULL);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');"
            "INSERT INTO providers VALUES ('disabled','停用方','DIS_API_KEY',0,'deepseek');"
            "INSERT INTO providers VALUES ('noendpoint','无接入点','NO_API_KEY',1,'deepseek');"
            "INSERT INTO endpoints VALUES ('e1','deepseek',1);"
            "INSERT INTO endpoints VALUES ('e2','disabled',1);"
            "INSERT INTO endpoints VALUES ('e3','noendpoint',0);"
        )
        conn.commit()
        conn.close()
        now = "2026-12-17T00:00:00Z"
        store.sync_template_sources(
            str(self.admin), "deepseek",
            [
                {"source_id": "pricing", "kind": "price", "url": PRICE_URL, "label": "DeepSeek 定价", "extract_hint": "", "enabled_by_default": True},
                {"source_id": "models", "kind": "model", "url": MODELS_URL, "label": "DeepSeek 模型", "extract_hint": "", "enabled_by_default": False},
            ],
            now_iso=now,
        )
        snapshot_id = store.save_snapshot(
            str(self.admin), provider_id="deepseek", source_id="pricing", url=PRICE_URL,
            fetched_at=now, content_hash="hash-1", raw_hash="raw-1", http_status=200,
            content_type="text/html", title="DeepSeek 定价", text_content="deepseek-v4 $0.30",
            raw_body=b"deepseek-v4 $0.30", now_iso=now,
        )
        self.proposal_saved = store.persist_finding(
            str(self.admin), provider_id="deepseek", finding=finding(),
            source={"source_id": "pricing", "url": PRICE_URL}, snapshot_id=snapshot_id,
            observed_at=now, now_iso=now, analysis_mode="llm",
            analysis_model="deepseek-flash", prompt_version="tracking-v1",
        )
        self.proposal_id = self.proposal_saved["proposal_id"]
        store.create_run(
            str(self.admin), "tr_test", trigger="manual", triggered_by="acc-1",
            now_iso=now, provider_count=1, source_count=1,
        )
        store.add_run_item(
            str(self.admin), "tr_test", "deepseek", "pricing", status="changed",
            http_status=200, snapshot_id=snapshot_id,
        )
        store.finish_run(
            str(self.admin), "tr_test", status="completed", changed_count=1, failed_count=0,
            analysis_mode="llm", error_summary=None, now_iso="2026-12-17T00:01:00Z",
        )
        self.role = "platform_admin"
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root", "kind": "internal"}
        self.fake_runner = FakeRunner()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_tracking_allow_loopback", return_value=False),
            mock.patch.object(main, "_build_tracking_runner", side_effect=lambda: self.fake_runner),
        ]
        for patcher in self.patches:
            patcher.start()

    async def asyncTearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        await main.stop_tracking_scheduler()
        self.tmp.cleanup()

    async def request(self, method: str, path: str, body=None, headers=None):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, json=body, headers=headers)

    async def confirm_headers(self, kind: str, target: str, params: dict | None = None) -> dict[str, str]:
        response = await self.request(
            "POST", "/api/confirm/preview",
            {"kind": kind, "target": target, "params": params or {}},
        )
        return {"X-Confirm-Token": require_confirm_token(response, kind, target)}

    async def test_read_endpoints(self):
        response = await self.request("GET", "/api/tracking/overview")
        self.assertEqual(response.status_code, 200, response.text)
        overview = response.json()
        self.assertEqual(overview["pending"], {"total": 1, "by_type": {"price": 1}})
        self.assertEqual(overview["latest_proposals"][0]["id"], self.proposal_id)
        self.assertEqual(overview["latest_proposals"][0]["change_type"], "price")
        self.assertEqual(overview["latest_proposals"][0]["source_id"], "pricing")
        self.assertEqual(overview["latest_proposals"][0]["source_url"], PRICE_URL)
        self.assertEqual(overview["last_run"]["run_id"], "tr_test")
        self.assertEqual(overview["last_run"]["changed_count"], 1)
        self.assertEqual(overview["last_run"]["status"], "completed")

        response = await self.request("GET", "/api/tracking/providers")
        self.assertEqual(response.status_code, 200, response.text)
        providers = {item["provider_id"]: item for item in response.json()["providers"]}
        deepseek = providers["deepseek"]
        self.assertTrue(deepseek["tracking_enabled"])
        self.assertIsNone(deepseek["explicit_enabled"])
        self.assertEqual(deepseek["scope_status"], "default_on")
        self.assertEqual(deepseek["enabled_source_count"], 1)
        sources = {item["source_id"]: item for item in deepseek["sources"]}
        self.assertTrue(sources["pricing"]["enabled"])
        self.assertFalse(sources["models"]["enabled"])
        self.assertEqual(sources["pricing"]["last_error"], None) if "last_error" in sources["pricing"] else True
        self.assertFalse(providers["disabled"]["tracking_enabled"])
        self.assertEqual(providers["disabled"]["scope_status"], "provider_disabled")
        self.assertFalse(providers["noendpoint"]["tracking_enabled"])
        self.assertEqual(providers["noendpoint"]["scope_status"], "no_enabled_endpoints")

        response = await self.request("GET", "/api/tracking/runs?limit=5")
        self.assertEqual(response.status_code, 200, response.text)
        runs = response.json()["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run_id"], "tr_test")
        self.assertEqual(runs[0]["items"][0]["source_id"], "pricing")
        self.assertEqual(runs[0]["items"][0]["status"], "changed")
        for bad in ("0", "201"):
            bad_response = await self.request("GET", "/api/tracking/runs?limit=" + bad)
            self.assertEqual(bad_response.status_code, 422, bad)
            self.assertEqual(bad_response.json()["error"], "invalid_tracking_query")
        non_integer = await self.request("GET", "/api/tracking/runs?limit=abc")
        self.assertEqual(non_integer.status_code, 422)

        response = await self.request(
            "GET", f"/api/tracking/proposals?status=pending&change_type=price&provider_id=deepseek&limit=10"
        )
        self.assertEqual(response.status_code, 200, response.text)
        listing = response.json()
        self.assertEqual(listing["total"], 1)
        item = listing["proposals"][0]
        self.assertEqual(item["id"], self.proposal_id)
        self.assertEqual(item["target_op"], "price.publish")
        self.assertEqual(item["payload"]["proposed_fields"]["input_price_micros"], 250000)
        self.assertEqual(item["merge_count"], 1)
        for query, field in (
            ("status=bogus", "status"),
            ("change_type=bogus", "change_type"),
            ("provider_id=Bad%20Id", "provider_id"),
            ("limit=0", "limit"),
        ):
            bad_response = await self.request("GET", "/api/tracking/proposals?" + query)
            self.assertEqual(bad_response.status_code, 422, query)
            body = bad_response.json()
            self.assertEqual(body["error"], "invalid_tracking_query")
            self.assertEqual(body["field"], field)

        response = await self.request("GET", f"/api/tracking/proposals/{self.proposal_id}")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["proposal"]["id"], self.proposal_id)
        self.assertEqual(len(detail["evidence"]), 1)
        self.assertEqual(detail["evidence"][0]["excerpt"], "deepseek-v4 $0.25")
        self.assertEqual(detail["evidence"][0]["url"], PRICE_URL)
        self.assertEqual(len(detail["revisions"]), 1)
        self.assertEqual(detail["revisions"][0]["reason"], "initial")
        self.assertEqual([event["event"] for event in detail["events"]], ["discovered"])
        missing = await self.request("GET", "/api/tracking/proposals/tp_missing")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"], "tracking_proposal_not_found")
        invalid = await self.request("GET", "/api/tracking/proposals/bad%20id")
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["field"], "proposal_id")

    async def test_provider_and_source_writes_and_validation(self):
        response = await self.request("PUT", "/api/tracking/providers/deepseek", {"enabled": False})
        self.assertEqual(response.status_code, 200, response.text)
        provider = response.json()["provider"]
        self.assertFalse(provider["explicit_enabled"])
        self.assertFalse(provider["tracking_enabled"])
        self.assertEqual(provider["scope_status"], "explicit_off")
        response = await self.request("PUT", "/api/tracking/providers/deepseek", {"enabled": True})
        self.assertEqual(response.status_code, 200, response.text)
        provider = response.json()["provider"]
        self.assertTrue(provider["explicit_enabled"])
        self.assertTrue(provider["tracking_enabled"])
        self.assertEqual(provider["scope_status"], "explicit_on")
        for body, code, field in (
            ({}, 422, "enabled"),
            ({"enabled": "yes"}, 422, "enabled"),
            ({"enabled": True, "extra": 1}, 422, None),
        ):
            bad = await self.request("PUT", "/api/tracking/providers/deepseek", body)
            self.assertEqual(bad.status_code, code, body)
            self.assertEqual(bad.json()["error"], "invalid_tracking_request")
            if field:
                self.assertEqual(bad.json()["field"], field)
        missing_provider = await self.request("PUT", "/api/tracking/providers/no-such", {"enabled": True})
        self.assertEqual(missing_provider.status_code, 404)
        self.assertEqual(missing_provider.json()["error"], "tracking_provider_not_found")
        bad_provider = await self.request("PUT", "/api/tracking/providers/Bad%20Id", {"enabled": True})
        self.assertEqual(bad_provider.status_code, 422)

        # PUT 来源：覆盖并停用
        response = await self.request(
            "PUT", "/api/tracking/providers/deepseek/sources/pricing", {"label": "我的定价", "enabled": False}
        )
        self.assertEqual(response.status_code, 200, response.text)
        source = response.json()["source"]
        self.assertEqual(source["label"], "我的定价")
        self.assertFalse(source["enabled"])
        self.assertTrue(source["template_overridden"])
        self.assertEqual(source["origin"], "template")
        for body, status in (
            ({}, 422),
            ({"extra": 1}, 422),
            ({"enabled": "no"}, 422),
            ({"url": 123}, 422),
            ({"url": "http://public.example/pricing"}, 422),
            ({"label": ""}, 422),
        ):
            bad = await self.request("PUT", "/api/tracking/providers/deepseek/sources/pricing", body)
            self.assertEqual(bad.status_code, status, body)
            self.assertEqual(bad.json()["error"], "invalid_tracking_request")
        missing_source = await self.request(
            "PUT", "/api/tracking/providers/deepseek/sources/no-such", {"enabled": False}
        )
        self.assertEqual(missing_source.status_code, 404)
        self.assertEqual(missing_source.json()["error"], "tracking_source_not_found")

        # POST 自定义来源
        response = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources",
            {"source_id": "custom-news", "kind": "product", "url": "https://api-docs.deepseek.com/news/", "label": "官方新闻", "enabled_by_default": True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()["source"]
        self.assertEqual(created["source_id"], "custom-news")
        self.assertEqual(created["origin"], "custom")
        self.assertTrue(created["template_overridden"])
        self.assertTrue(created["enabled"])
        duplicate = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources",
            {"source_id": "custom-news", "kind": "product", "url": "https://api-docs.deepseek.com/news/", "label": "官方新闻"},
        )
        self.assertEqual(duplicate.status_code, 422)
        unknown = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources",
            {"source_id": "x", "kind": "product", "url": "https://example.com/x", "label": "x", "extra": 1},
        )
        self.assertEqual(unknown.status_code, 422)
        missing_provider_post = await self.request(
            "POST", "/api/tracking/providers/no-such/sources",
            {"source_id": "x", "kind": "product", "url": "https://example.com/x", "label": "x"},
        )
        self.assertEqual(missing_provider_post.status_code, 404)
        bad_kind = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources",
            {"source_id": "x", "kind": "bogus", "url": "https://example.com/x", "label": "x"},
        )
        self.assertEqual(bad_kind.status_code, 422)

    async def test_manual_run_endpoint(self):
        response = await self.request(
            "POST", "/api/tracking/run",
            headers=await self.confirm_headers("tracking_run", "all", {}),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["run_id"], "tr_fake")
        self.assertEqual(self.fake_runner.calls, [{"trigger": "manual", "triggered_by": "acc-1"}])

        self.fake_runner.result = {"ok": False, "status": "busy", "error": "run_in_progress"}
        busy = await self.request(
            "POST", "/api/tracking/run",
            headers=await self.confirm_headers("tracking_run", "all", {}),
        )
        self.assertEqual(busy.status_code, 409)
        self.assertEqual(busy.json()["error"], "tracking_run_in_progress")
        self.assertEqual(busy.json()["result"]["status"], "busy")

        self.fake_runner.result = {"ok": False, "status": "failed", "error_summary": "模板不可用"}
        failed = await self.request(
            "POST", "/api/tracking/run",
            headers=await self.confirm_headers("tracking_run", "all", {}),
        )
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json()["error"], "tracking_run_failed")
        self.assertIn("模板不可用", failed.json()["detail"])

        self.fake_runner.error = store.TrackingNotReady("管理库还没有跟踪表")
        error = await self.request(
            "POST", "/api/tracking/run",
            headers=await self.confirm_headers("tracking_run", "all", {}),
        )
        self.assertEqual(error.status_code, 503)
        self.assertEqual(error.json()["error"], "tracking_not_ready")

    async def test_retry_source_endpoint(self):
        self.fake_runner.calls.clear()
        response = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources/pricing/retry",
            headers=await self.confirm_headers("tracking_run", "deepseek/pricing", {}),
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["run_id"], "tr_fake")
        self.assertEqual(body["provider_id"], "deepseek")
        self.assertEqual(body["source_id"], "pricing")
        self.assertEqual(
            self.fake_runner.calls,
            [{"trigger": "manual", "triggered_by": "acc-1", "provider_id": "deepseek", "source_id": "pricing"}],
        )

        # 停用来源不允许重试
        disabled = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources/models/retry"
        )
        self.assertEqual(disabled.status_code, 422, disabled.text)
        self.assertEqual(disabled.json()["error"], "invalid_tracking_request")
        self.assertEqual(disabled.json()["field"], "source_id")

        bad_id = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources/Bad%20Id/retry"
        )
        self.assertEqual(bad_id.status_code, 422)
        missing_provider = await self.request(
            "POST", "/api/tracking/providers/no-such/sources/pricing/retry"
        )
        self.assertEqual(missing_provider.status_code, 404)
        self.assertEqual(missing_provider.json()["error"], "tracking_provider_not_found")
        missing_source = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources/no-such/retry"
        )
        self.assertEqual(missing_source.status_code, 404)
        self.assertEqual(missing_source.json()["error"], "tracking_source_not_found")

        self.fake_runner.result = {"ok": False, "status": "busy", "error": "run_in_progress"}
        busy = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources/pricing/retry",
            headers=await self.confirm_headers("tracking_run", "deepseek/pricing", {}),
        )
        self.assertEqual(busy.status_code, 409)
        self.assertEqual(busy.json()["error"], "tracking_run_in_progress")
        self.fake_runner.result = {"ok": False, "status": "failed", "error_summary": "模板不可用"}
        failed = await self.request(
            "POST", "/api/tracking/providers/deepseek/sources/pricing/retry",
            headers=await self.confirm_headers("tracking_run", "deepseek/pricing", {}),
        )
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json()["error"], "tracking_run_failed")

    async def test_run_endpoint_optional_filter(self):
        self.fake_runner.calls.clear()
        first_body = {"provider_id": "deepseek"}
        response = await self.request(
            "POST", "/api/tracking/run", first_body,
            headers=await self.confirm_headers("tracking_run", "deepseek", first_body),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self.fake_runner.calls,
            [{"trigger": "manual", "triggered_by": "acc-1", "provider_id": "deepseek"}],
        )
        second_body = {"provider_id": "deepseek", "source_id": "pricing"}
        response = await self.request(
            "POST", "/api/tracking/run", second_body,
            headers=await self.confirm_headers("tracking_run", "deepseek/pricing", second_body),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self.fake_runner.calls[-1],
            {"trigger": "manual", "triggered_by": "acc-1", "provider_id": "deepseek", "source_id": "pricing"},
        )
        for body, status in (
            ({"source_id": "pricing"}, 422),
            ({"provider_id": "deepseek", "source_id": "Bad Id"}, 422),
            ({"provider_id": "no-such"}, 404),
            ({"provider_id": "deepseek", "source_id": "no-such"}, 404),
            ({"provider_id": "deepseek", "extra": 1}, 422),
        ):
            bad = await self.request("POST", "/api/tracking/run", body)
            self.assertEqual(bad.status_code, status, body)

    async def test_auth_and_permission_guard(self):
        self.role = "internal_readonly"
        self.assertEqual((await self.request("GET", "/api/tracking/overview")).status_code, 200)
        self.assertEqual((await self.request("GET", "/api/tracking/providers")).status_code, 200)
        self.assertEqual((await self.request("GET", "/api/tracking/runs")).status_code, 200)
        self.assertEqual((await self.request("GET", "/api/tracking/proposals")).status_code, 200)
        for method, path, body in (
            ("PUT", "/api/tracking/providers/deepseek", {"enabled": False}),
            ("PUT", "/api/tracking/providers/deepseek/sources/pricing", {"enabled": False}),
            ("POST", "/api/tracking/providers/deepseek/sources", {"source_id": "x"}),
            ("POST", "/api/tracking/run", None),
            ("POST", "/api/tracking/providers/deepseek/sources/pricing/retry", None),
        ):
            denied = await self.request(method, path, body)
            self.assertEqual(denied.status_code, 403, (method, path))
            self.assertEqual(denied.json()["action"], "config.write")
            self.assertEqual(denied.json()["reason"], "forbidden")
        self.ctx = None
        unauth = await self.request("GET", "/api/tracking/overview")
        self.assertEqual(unauth.status_code, 401)
        self.assertEqual(unauth.json()["error"], "unauthenticated")
        unauth_put = await self.request("PUT", "/api/tracking/providers/deepseek", {"enabled": True})
        self.assertEqual(unauth_put.status_code, 401)

    async def test_missing_tables_and_route_classification(self):
        broken = Path(self.tmp.name) / "broken.db"
        conn = sqlite3.connect(broken)
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "ADMIN_DB", str(broken)):
            response = await self.request("GET", "/api/tracking/overview")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"], "tracking_not_ready")
            providers = await self.request("GET", "/api/tracking/providers")
            self.assertEqual(providers.status_code, 503)
            runs = await self.request("GET", "/api/tracking/runs")
            self.assertEqual(runs.status_code, 503)
        self.assertEqual(perm.classify_route("GET", "/api/tracking/overview"), ("action", "config.read"))
        self.assertEqual(perm.classify_route("GET", "/api/tracking/providers"), ("action", "config.read"))
        self.assertEqual(perm.classify_route("PUT", "/api/tracking/providers/deepseek"), ("action", "config.write"))
        self.assertEqual(
            perm.classify_route("PUT", "/api/tracking/providers/deepseek/sources/pricing"),
            ("action", "config.write"),
        )
        self.assertEqual(
            perm.classify_route("POST", "/api/tracking/providers/deepseek/sources"),
            ("action", "config.write"),
        )
        self.assertEqual(perm.classify_route("GET", "/api/tracking/runs"), ("action", "config.read"))
        self.assertEqual(perm.classify_route("POST", "/api/tracking/run"), ("action", "config.write"))
        self.assertEqual(
            perm.classify_route("POST", "/api/tracking/providers/deepseek/sources/pricing/retry"),
            ("action", "config.write"),
        )
        self.assertEqual(perm.classify_route("GET", "/api/tracking/proposals"), ("action", "config.read"))
        self.assertEqual(
            perm.classify_route("GET", "/api/tracking/proposals/tp_1"), ("action", "config.read")
        )
        self.assertIsNone(perm.classify_route("DELETE", "/api/tracking/proposals/tp_1"))


class SchedulerWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self.tmp.name) / "reg.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_timezone_offset_reuses_usage_setting_and_defaults_to_plus8(self):
        with mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            self.assertEqual(main.tracking_timezone_offset_minutes(), 480)
        conn = sqlite3.connect(self.registry)
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            self.assertEqual(main.tracking_timezone_offset_minutes(), 480)
            conn = sqlite3.connect(self.registry)
            conn.execute("INSERT OR REPLACE INTO settings VALUES ('usage.day_offset', '+09:00')")
            conn.commit()
            conn.close()
            self.assertEqual(main.tracking_timezone_offset_minutes(), 540)
            conn = sqlite3.connect(self.registry)
            conn.execute("INSERT OR REPLACE INTO settings VALUES ('usage.day_offset', 'bad')")
            conn.commit()
            conn.close()
            self.assertEqual(main.tracking_timezone_offset_minutes(), 480)

    def test_build_runner_uses_env_and_paths(self):
        with mock.patch.object(main, "ADMIN_DB", "/tmp/a.db"), mock.patch.object(main, "REGISTRY_DB", "/tmp/r.db"):
            with mock.patch.dict(os.environ, {"TRACKING_ALLOW_LOOPBACK": "1"}, clear=False):
                runner = main._build_tracking_runner()
        self.assertEqual(runner.admin_db, "/tmp/a.db")
        self.assertEqual(runner.registry_db, "/tmp/r.db")
        self.assertTrue(runner.allow_loopback)
        self.assertIsNotNone(runner.notifier)

    async def test_startup_scheduler_disabled_invalid_and_enabled_tick(self):
        class StubRunner:
            def __init__(self):
                self.calls = []

            def run_once(self, **kwargs):
                self.calls.append(kwargs)
                return {
                    "ok": True, "run_id": "tr_sched", "status": "completed",
                    "changed_count": 0, "failed_count": 0,
                }

        stub = StubRunner()
        with mock.patch.dict(os.environ, {"TRACKING_ENABLED": "", "TRACKING_DAILY_AT": "03:30"}, clear=False):
            self.assertFalse(await main.start_tracking_scheduler(stub))
        self.assertIsNone(main._TRACKING_SCHEDULER_TASK)

        with mock.patch.dict(os.environ, {"TRACKING_ENABLED": "1", "TRACKING_DAILY_AT": "bad"}, clear=False):
            self.assertFalse(await main.start_tracking_scheduler(stub))
        self.assertIsNone(main._TRACKING_SCHEDULER_TASK)

        with mock.patch.object(main, "REGISTRY_DB", str(self.registry)):
            with mock.patch.dict(os.environ, {"TRACKING_ENABLED": "1", "TRACKING_DAILY_AT": "00:00"}, clear=False):
                self.assertTrue(await main.start_tracking_scheduler(stub, interval_seconds=0.01))
                self.assertFalse(await main.start_tracking_scheduler(stub, interval_seconds=0.01))
                for _ in range(40):
                    if stub.calls:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(stub.calls, "到点后应触发一次每日运行")
                self.assertEqual(stub.calls[0], {"trigger": "daily", "triggered_by": "scheduler"})
                await main.stop_tracking_scheduler()
                self.assertIsNone(main._TRACKING_SCHEDULER_TASK)
                self.assertIsNone(main._TRACKING_SCHEDULER_STOP)
                count = len(stub.calls)
                await asyncio.sleep(0.04)
                self.assertEqual(len(stub.calls), count)
        # 测试结束时确保调度任务已停止

    def test_scheduler_default_disabled_and_parse_daily_at(self):
        self.assertEqual(tracking_scheduler.daily_at_from_env({}), "03:30")
        self.assertFalse(tracking_scheduler.tracking_enabled_from_env({}))

    async def test_lifespan_starts_and_stops_scheduler_when_enabled(self):
        class StubRunner:
            def run_once(self, **kwargs):
                return {"ok": True, "run_id": "tr_life", "status": "completed"}

        try:
            with mock.patch.dict(os.environ, {"TRACKING_ENABLED": "1", "TRACKING_DAILY_AT": "23:59"}, clear=False):
                with mock.patch.object(main, "_build_tracking_runner", side_effect=lambda: StubRunner()):
                    async with main.app.router.lifespan_context(main.app):
                        self.assertIsNotNone(main._TRACKING_SCHEDULER_TASK)
                    self.assertIsNone(main._TRACKING_SCHEDULER_TASK)
                    self.assertIsNone(main._TRACKING_SCHEDULER_STOP)
        finally:
            await main.stop_tracking_scheduler()


if __name__ == "__main__":
    unittest.main()
