"""V1.2 WP5A：运行编排、快照、提案合并、告警、单飞锁与每日调度单测。"""

from __future__ import annotations

import copy
import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import httpx

from server.auth.store import AuthStore
from server.tracking import common, fetcher, runner as runner_module, scheduler, sources, store
from server.tracking.runner import TrackingRunner

PRICE_URL = "https://api-docs.deepseek.com/pricing/"
MODELS_URL = "https://api-docs.deepseek.com/models/"
CUSTOM_URL = "https://custom.example/feed/"

PRESETS = [
    {
        "preset_id": "deepseek",
        "data_sources": [
            {
                "source_id": "pricing", "kind": "price", "url": PRICE_URL,
                "label": "DeepSeek 定价", "extract_hint": "提取模型单价", "enabled_by_default": True,
            },
            {
                "source_id": "models", "kind": "model", "url": MODELS_URL,
                "label": "DeepSeek 模型", "enabled_by_default": False,
            },
        ],
    }
]


def finding(**overrides):
    item = {
        "change_type": "price",
        "change_level": "warning",
        "title": "DeepSeek 输入价格变化",
        "logical_key_hint": "deepseek-v4",
        "summary": "输入单价从 0.30 调整到 0.25 美元。",
        "proposed_fields": {"id": "deepseek-v4", "input_price_micros": 250000},
        "effective_from": "2027-01-01T00:00:00+08:00",
        "effective_to": None,
        "evidence": [
            {"excerpt": "deepseek-v4 $0.30 -> $0.25", "url": PRICE_URL, "source_id": "pricing"}
        ],
        "confidence": 0.9,
        "requires_review": False,
    }
    item.update(overrides)
    return item


class FakeFetcher:
    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.pages.get(url)
        if isinstance(value, Exception):
            raise value
        if callable(value):
            value = value(url, kwargs)
        if isinstance(value, dict):
            return copy.deepcopy(value)
        raw = str(value if value is not None else "").encode("utf-8")
        return {
            "url": url,
            "status": 200,
            "content_type": "text/html; charset=utf-8",
            "raw_bytes": raw,
            "raw_hash": common.sha256_hex(raw),
        }


class RunnerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        AuthStore(self.admin).initialize()
        self.registry = Path(self.tmp.name) / "reg.db"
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
        self.clock = "2026-12-16T03:00:00Z"
        self.fetch = FakeFetcher()
        self.model_calls = []
        self.notifications = []

    def tearDown(self):
        self.tmp.cleanup()

    def make_runner(self, **overrides):
        options = {
            "presets": PRESETS,
            "fetch": self.fetch,
            "model_call": self.model_call,
            "host_limiter": fetcher.HostRateLimiter(min_interval=0),
            "now_fn": lambda: self.clock,
            "notifier": lambda event, detail: self.notifications.append((event, detail)),
            "prune_snapshots": False,
        }
        options.update(overrides)
        return TrackingRunner(str(self.admin), str(self.registry), **options)

    def model_call(self, messages):
        self.model_calls.append(messages)
        summary = "输入单价从 0.30 调整到 0.25 美元。" if len(self.model_calls) == 1 else "第二次变化，继续调价。"
        return json.dumps({"findings": [finding(summary=summary)]}, ensure_ascii=False)


class RunnerFlowTests(RunnerTestBase):
    def test_baseline_unchanged_changed_proposal_and_merge(self):
        self.fetch.pages[PRICE_URL] = "<html><body><h1>DeepSeek Pricing</h1><p>deepseek-v4 $0.30</p></body></html>"
        runner = self.make_runner()
        first = runner.run_once(trigger="manual", triggered_by="admin")
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["provider_count"], 1)
        self.assertEqual(first["source_count"], 1)
        self.assertEqual(first["baseline_count"], 1)
        self.assertEqual(first["changed_count"], 0)
        self.assertEqual(first["failed_count"], 0)
        self.assertEqual(first["proposals_created"], 0)
        self.assertEqual(len(self.model_calls), 0)
        run_row = store.get_run(str(self.admin), first["run_id"])
        self.assertEqual(run_row["status"], "completed")
        self.assertEqual([item["status"] for item in run_row["items"]], ["baseline"])
        source_rows = store.load_tracking_sources(str(self.admin), provider_id="deepseek")
        self.assertEqual({row["source_id"]: row["enabled"] for row in source_rows}, {"models": False, "pricing": True})
        pricing = next(row for row in source_rows if row["source_id"] == "pricing")
        self.assertTrue(pricing["last_content_hash"])
        self.assertEqual(pricing["last_http_status"], 200)
        self.assertIsNotNone(pricing["last_snapshot_id"])
        self.assertIsNone(pricing["last_error"])
        count = sqlite3.connect(self.admin).execute("SELECT COUNT(*) FROM tracking_snapshots").fetchone()[0]
        self.assertEqual(count, 1)
        snapshot = store.latest_snapshot(str(self.admin), "deepseek", "pricing")
        assert snapshot is not None
        self.assertIn("deepseek-v4 $0.30", snapshot["text_content"])
        self.assertEqual(gzip.decompress(snapshot["raw_body_gz"]).decode("utf-8").count("DeepSeek Pricing"), 1)

        # 内容不变：不保存新快照、不分析
        self.clock = "2026-12-16T04:00:00Z"
        second = runner.run_once()
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["unchanged_count"], 1)
        self.assertEqual(second["changed_count"], 0)
        self.assertEqual(second["proposals_created"], 0)
        self.assertEqual(len(self.model_calls), 0)
        self.assertEqual(len(self.fetch.calls), 2)
        self.assertEqual(
            sqlite3.connect(self.admin).execute("SELECT COUNT(*) FROM tracking_snapshots").fetchone()[0], 1
        )
        second_run = store.get_run(str(self.admin), second["run_id"])
        self.assertEqual([item["status"] for item in second_run["items"]], ["unchanged"])

        # 内容变化：保存快照、触发分析、生成待处理提案
        self.fetch.pages[PRICE_URL] = "<html><body><h1>DeepSeek Pricing</h1><p>deepseek-v4 $0.25</p><p>新模型 deepseek-v5 即将上线</p></body></html>"
        self.clock = "2026-12-17T03:00:00Z"
        third = runner.run_once()
        self.assertTrue(third["ok"], third)
        self.assertEqual(third["changed_count"], 1)
        self.assertEqual(third["proposals_created"], 1)
        self.assertEqual(third["proposals_merged"], 0)
        self.assertEqual(third["analysis_mode"], "llm")
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual(
            sqlite3.connect(self.admin).execute("SELECT COUNT(*) FROM tracking_snapshots").fetchone()[0], 2
        )
        proposals = store.list_proposals(str(self.admin), status="pending")
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(proposal["change_type"], "price")
        self.assertEqual(proposal["change_level"], "warning")
        self.assertEqual(proposal["target_op"], "price.publish")
        self.assertEqual(proposal["logical_key"], "price|deepseek|deepseek-v4")
        self.assertEqual(proposal["status"], "pending")
        self.assertEqual(proposal["merge_count"], 1)
        self.assertEqual(proposal["analysis_mode"], "llm")
        self.assertEqual(proposal["analysis_model"], "deepseek-flash")
        self.assertEqual(proposal["prompt_version"], "tracking-v1")
        self.assertEqual(proposal["confidence"], 0.9)
        self.assertEqual(proposal["effective_from"], "2026-12-31T16:00:00Z")
        self.assertEqual(proposal["payload_json"]["proposed_fields"]["input_price_micros"], 250000)
        evidence = sqlite3.connect(self.admin).execute(
            "SELECT snapshot_id, is_latest, excerpt, url, source_id FROM tracking_proposal_evidence WHERE proposal_id = ?",
            (proposal["id"],),
        ).fetchall()
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0][0], third["changed_count"] and store.latest_snapshot(str(self.admin), "deepseek", "pricing")["id"])
        self.assertEqual(evidence[0][1], 1)
        self.assertEqual(evidence[0][4], "pricing")
        revisions = sqlite3.connect(self.admin).execute(
            "SELECT revision, reason FROM tracking_proposal_revisions WHERE proposal_id = ? ORDER BY revision",
            (proposal["id"],),
        ).fetchall()
        self.assertEqual(revisions, [(1, "initial")])
        events = sqlite3.connect(self.admin).execute(
            "SELECT event FROM tracking_events WHERE proposal_id = ? ORDER BY id", (proposal["id"],)
        ).fetchall()
        self.assertEqual([row[0] for row in events], ["discovered"])
        pricing = next(
            row for row in store.load_tracking_sources(str(self.admin), provider_id="deepseek")
            if row["source_id"] == "pricing"
        )
        self.assertEqual(pricing["last_changed_at"], "2026-12-17T03:00:00Z")
        third_run = store.get_run(str(self.admin), third["run_id"])
        self.assertEqual([item["status"] for item in third_run["items"]], ["changed"])

        # 同内容再次运行：不变
        self.clock = "2026-12-17T04:00:00Z"
        fourth = runner.run_once()
        self.assertEqual(fourth["unchanged_count"], 1)
        self.assertEqual(len(store.list_proposals(str(self.admin), status="pending")), 1)

        # 再次变化，同一逻辑键：合并待处理提案，保留旧证据并追加修订
        self.fetch.pages[PRICE_URL] = "<html><body><h1>DeepSeek Pricing</h1><p>deepseek-v4 $0.20</p></body></html>"
        self.clock = "2026-12-18T03:00:00Z"
        fifth = runner.run_once()
        self.assertTrue(fifth["ok"], fifth)
        self.assertEqual(fifth["changed_count"], 1)
        self.assertEqual(fifth["proposals_created"], 0)
        self.assertEqual(fifth["proposals_merged"], 1)
        proposals_after = store.list_proposals(str(self.admin), status="pending")
        self.assertEqual(len(proposals_after), 1)
        merged = proposals_after[0]
        self.assertEqual(merged["id"], proposal["id"])
        self.assertEqual(merged["merge_count"], 2)
        self.assertEqual(merged["last_seen_at"], "2026-12-18T03:00:00Z")
        self.assertEqual(merged["payload_json"]["summary"], "第二次变化，继续调价。")
        evidence_after = sqlite3.connect(self.admin).execute(
            "SELECT snapshot_id, is_latest FROM tracking_proposal_evidence WHERE proposal_id = ? ORDER BY id",
            (proposal["id"],),
        ).fetchall()
        self.assertEqual(len(evidence_after), 2)
        self.assertEqual([row[1] for row in evidence_after], [0, 1])
        revisions_after = sqlite3.connect(self.admin).execute(
            "SELECT revision, reason FROM tracking_proposal_revisions WHERE proposal_id = ? ORDER BY revision",
            (proposal["id"],),
        ).fetchall()
        self.assertEqual(revisions_after, [(1, "initial"), (2, "merge")])
        events_after = sqlite3.connect(self.admin).execute(
            "SELECT event FROM tracking_events WHERE proposal_id = ? ORDER BY id", (proposal["id"],)
        ).fetchall()
        self.assertEqual([row[0] for row in events_after], ["discovered", "merged"])

    def test_rule_fallback_when_model_unconfigured(self):
        self.fetch.pages[PRICE_URL] = "<html><body><p>$0.30</p></body></html>"
        runner = self.make_runner(model_call=None, prune_snapshots=False)
        with mock.patch.dict(os.environ, {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""}, clear=False):
            first = runner.run_once()
            self.assertEqual(first["baseline_count"], 1)
            self.fetch.pages[PRICE_URL] = "<html><body><p>$0.25</p></body></html>"
            self.clock = "2026-12-17T03:00:00Z"
            second = runner.run_once()
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["analysis_mode"], "rule")
        self.assertEqual(second["proposals_created"], 1)
        proposals = store.list_proposals(str(self.admin), status="pending")
        self.assertEqual(len(proposals), 1)
        item = proposals[0]
        self.assertEqual(item["change_type"], "other")
        self.assertIsNone(item["target_op"])
        self.assertEqual(item["analysis_mode"], "rule")
        self.assertIsNone(item["analysis_model"])
        self.assertEqual(item["confidence"], 0.0)
        self.assertTrue(item["payload_json"]["requires_review"])
        self.assertEqual(item["payload_json"]["proposed_fields"], {})
        self.assertIn("规则回退", item["payload_json"]["summary"])
        # 不落模型密钥、不生成写入操作
        db_bytes = self.admin.read_bytes()
        for marker in (b"sk-", b"DEEPSEEK_API_KEY"):
            self.assertNotIn(marker, db_bytes)
        # 分析不可用信号落 tracking_events（proposal_id 为空），供 tracking_failure 规则连续计数
        signals = sqlite3.connect(self.admin).execute(
            "SELECT event, detail_json FROM tracking_events WHERE proposal_id IS NULL ORDER BY id"
        ).fetchall()
        self.assertEqual([row[0] for row in signals], ["analysis_unavailable"])
        signal = json.loads(signals[0][1])
        self.assertEqual(signal["provider_id"], "deepseek")
        self.assertEqual(signal["source_id"], "pricing")
        self.assertEqual(signal["analysis_mode"], "rule")
        self.assertEqual(signal["run_id"], second["run_id"])
        self.assertIn("fallback_reason", signal)

    def test_analysis_llm_signal_recorded(self):
        self.fetch.pages[PRICE_URL] = "<html><body><p>$0.30</p></body></html>"
        runner = self.make_runner(prune_snapshots=False)
        first = runner.run_once()
        self.assertEqual(first["baseline_count"], 1)
        self.fetch.pages[PRICE_URL] = "<html><body><p>$0.25</p></body></html>"
        self.clock = "2026-12-17T03:00:00Z"
        second = runner.run_once()
        self.assertEqual(second["analysis_mode"], "llm")
        signals = sqlite3.connect(self.admin).execute(
            "SELECT event, detail_json FROM tracking_events WHERE proposal_id IS NULL ORDER BY id"
        ).fetchall()
        self.assertEqual([row[0] for row in signals], ["analysis_llm"])
        self.assertEqual(json.loads(signals[0][1])["analysis_mode"], "llm")

    def test_single_source_run_only_fetches_target(self):
        self.fetch.pages[PRICE_URL] = "<html><body><p>$0.30</p></body></html>"
        runner = self.make_runner(prune_snapshots=False)
        first = runner.run_once()
        self.assertEqual(first["baseline_count"], 1)
        self.assertEqual([url for url, _ in self.fetch.calls], [PRICE_URL])
        store.override_source(
            str(self.admin), "deepseek", "models", enabled=True, now_iso=self.clock,
        )
        self.fetch.calls.clear()
        self.fetch.pages[PRICE_URL] = "<html><body><p>$0.10 已变价</p></body></html>"
        self.fetch.pages[MODELS_URL] = "<html><body><p>deepseek-v4 models</p></body></html>"
        self.clock = "2026-12-17T03:00:00Z"
        retry = runner.run_once(trigger="manual", triggered_by="acc-1", provider_id="deepseek", source_id="models")
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["provider_count"], 1)
        self.assertEqual(retry["source_count"], 1)
        self.assertEqual(retry["baseline_count"], 1)
        self.assertEqual([url for url, _ in self.fetch.calls], [MODELS_URL])
        run_row = store.get_run(str(self.admin), retry["run_id"])
        self.assertEqual([(item["provider_id"], item["source_id"], item["status"]) for item in run_row["items"]],
                         [("deepseek", "models", "baseline")])
        # pricing 未被本次重试抓取：仍无新快照变化
        pricing_source = next(
            row for row in store.load_tracking_sources(str(self.admin), provider_id="deepseek")
            if row["source_id"] == "pricing"
        )
        self.assertEqual(pricing_source["last_snapshot_id"], store.latest_snapshot(str(self.admin), "deepseek", "pricing")["id"])

    def test_single_source_run_respects_single_flight_lock(self):
        runner = self.make_runner(prune_snapshots=False)
        self.assertTrue(runner_module._RUN_LOCK.acquire(blocking=False))
        try:
            result = runner.run_once(provider_id="deepseek", source_id="pricing")
        finally:
            runner_module._RUN_LOCK.release()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "busy")
        self.assertEqual(self.fetch.calls, [])


class RunnerFailureTests(RunnerTestBase):
    def test_failure_streak_alert_parse_fail_and_snapshot_preserved(self):
        self.fetch.pages[PRICE_URL] = "<html><body><p>原始价格</p></body></html>"
        runner = self.make_runner()
        first = runner.run_once()
        self.assertEqual(first["baseline_count"], 1)
        snapshot_id = store.latest_snapshot(str(self.admin), "deepseek", "pricing")["id"]
        self.fetch.pages[PRICE_URL] = fetcher.FetchError("timeout", "抓取超时")
        for index in range(1, 5):
            self.clock = f"2026-12-{16 + index}T03:00:00Z"
            result = runner.run_once()
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["failed_count"], 1)
            self.assertEqual(result["changed_count"], 0)
            self.assertIn("timeout: 抓取超时", result["error_summary"])
            if index < 3:
                self.assertEqual(self.notifications, [])
            elif index == 3:
                self.assertEqual([event for event, _ in self.notifications], ["source_failure_alert"])
                detail = self.notifications[0][1]
                self.assertEqual(detail["failure_streak"], 3)
                self.assertEqual(detail["code"], "timeout")
                self.assertEqual(detail["provider_id"], "deepseek")
                self.assertEqual(detail["source_id"], "pricing")
        self.assertEqual(len(self.notifications), 1)
        source = next(
            row for row in store.load_tracking_sources(str(self.admin), provider_id="deepseek")
            if row["source_id"] == "pricing"
        )
        self.assertIn("timeout: 抓取超时", source["last_error"])
        self.assertEqual(store.source_failure_streak(str(self.admin), "deepseek", "pricing"), 4)
        self.assertEqual(store.latest_snapshot(str(self.admin), "deepseek", "pricing")["id"], snapshot_id)
        run_row = store.get_run(str(self.admin), result["run_id"])
        self.assertEqual(run_row["failed_count"], 1)
        self.assertEqual(run_row["items"][0]["status"], "failed")
        self.assertEqual(run_row["items"][0]["error"], "timeout: 抓取超时")

        # 结构解析失败（不支持内容类型）立即提示
        self.fetch.pages[PRICE_URL] = {
            "url": PRICE_URL, "status": 200, "content_type": "image/png",
            "raw_bytes": b"\x89PNG", "raw_hash": common.sha256_hex(b"\x89PNG"),
        }
        self.clock = "2026-12-21T03:00:00Z"
        parse_result = runner.run_once()
        self.assertTrue(parse_result["ok"], parse_result)
        self.assertEqual(parse_result["failed_count"], 1)
        self.assertIn("unsupported_content", parse_result["error_summary"])
        self.assertEqual([event for event, _ in self.notifications], ["source_failure_alert", "source_parse_failed"])
        self.assertEqual(self.notifications[-1][1]["code"], "unsupported_content")
        events = sqlite3.connect(self.admin).execute(
            "SELECT event FROM tracking_events ORDER BY id"
        ).fetchall()
        self.assertEqual([row[0] for row in events], ["source_failure_alert", "source_parse_failed"])


class RunnerScopeAndTemplateTests(RunnerTestBase):
    def test_scope_explicit_flags_and_template_sync_preserves_override(self):
        # 显式关闭 deepseek：不进入任务
        store.set_provider_tracking(str(self.admin), "deepseek", False, actor="admin", now_iso=self.clock)
        self.fetch.pages[PRICE_URL] = "<html><body>price</body></html>"
        runner = self.make_runner()
        skipped = runner.run_once()
        self.assertTrue(skipped["ok"], skipped)
        self.assertEqual(skipped["provider_count"], 0)
        self.assertEqual(skipped["source_count"], 0)
        self.assertEqual(self.fetch.calls, [])
        # 显式开启停用接入方 / 无启用接入点接入方：仍不抓取
        store.set_provider_tracking(str(self.admin), "deepseek", False, actor="admin", now_iso=self.clock)
        store.set_provider_tracking(str(self.admin), "disabled", True, actor="admin", now_iso=self.clock)
        store.set_provider_tracking(str(self.admin), "noendpoint", True, actor="admin", now_iso=self.clock)
        skipped2 = runner.run_once()
        self.assertEqual(skipped2["provider_count"], 0)
        self.assertEqual(self.fetch.calls, [])
        # 恢复开启后同步模板
        store.set_provider_tracking(str(self.admin), "deepseek", True, actor="admin", now_iso=self.clock)
        self.fetch.pages[PRICE_URL] = "<html><body>price v1</body></html>"
        first = runner.run_once()
        self.assertEqual(first["baseline_count"], 1)
        rows = store.load_tracking_sources(str(self.admin), provider_id="deepseek")
        self.assertEqual({row["source_id"] for row in rows}, {"pricing", "models"})
        # 用户覆盖 + 自定义来源；模板改动不覆盖用户覆盖项，自定义来源继续抓取
        store.override_source(
            str(self.admin), "deepseek", "pricing", enabled=True, label="我的定价源",
            now_iso="2026-12-16T05:00:00Z",
        )
        store.create_custom_source(
            str(self.admin), "deepseek",
            {"source_id": "custom", "kind": "changelog", "url": CUSTOM_URL, "label": "自定义更新", "enabled_by_default": True},
            now_iso="2026-12-16T05:01:00Z",
        )
        changed_presets = [{
            "preset_id": "deepseek",
            "data_sources": [
                {
                    "source_id": "pricing", "kind": "price", "url": MODELS_URL,
                    "label": "模板要改的标签", "enabled_by_default": True,
                }
            ],
        }]
        self.fetch.pages[CUSTOM_URL] = "<html><body>custom page</body></html>"
        self.clock = "2026-12-17T03:00:00Z"
        second = self.make_runner(presets=changed_presets).run_once()
        self.assertTrue(second["ok"], second)
        # pricing（被覆盖）+ custom 两个启用来源都抓取
        self.assertEqual(second["source_count"], 2)
        self.assertEqual(second["baseline_count"], 1)
        self.assertEqual(second["unchanged_count"], 1)
        urls_called = [url for url, _ in self.fetch.calls[-2:]]
        self.assertEqual(sorted(urls_called), sorted([PRICE_URL, CUSTOM_URL]))
        rows_after = store.load_tracking_sources(str(self.admin), provider_id="deepseek")
        pricing = next(row for row in rows_after if row["source_id"] == "pricing")
        self.assertEqual(pricing["label"], "我的定价源")
        self.assertEqual(pricing["url"], PRICE_URL)
        self.assertTrue(pricing["template_overridden"])
        custom = next(row for row in rows_after if row["source_id"] == "custom")
        self.assertTrue(custom["enabled"])
        self.assertEqual(custom["origin"], "custom")
        # 模板删除 models 未覆盖来源 -> 停用但保留行
        models = next(row for row in rows_after if row["source_id"] == "models")
        self.assertFalse(models["enabled"])

    def test_template_unavailable_falls_back_or_fails_closed(self):
        self.fetch.pages[PRICE_URL] = "<html><body>price cached</body></html>"
        store.sync_template_sources(
            str(self.admin), "deepseek",
            sources.parse_template_sources(PRESETS[0]),
            now_iso=self.clock,
        )

        def broken_loader():
            raise RuntimeError("gateway_unreachable")

        runner = self.make_runner(presets=None, preset_loader=broken_loader)
        result = runner.run_once()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["baseline_count"], 1)
        self.assertEqual(len(self.fetch.calls), 1)
        # 没有任何已同步/自定义来源且模板不可用 -> 整体失败
        fresh = Path(self.tmp.name) / "fresh.db"
        AuthStore(fresh).initialize()
        fresh_runner = TrackingRunner(
            str(fresh), str(self.registry), presets=None, preset_loader=broken_loader,
            fetch=self.fetch, model_call=self.model_call,
            host_limiter=fetcher.HostRateLimiter(min_interval=0), now_fn=lambda: self.clock,
        )
        failed = fresh_runner.run_once()
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("template_unavailable", failed["error_summary"])
        self.assertIn("没有已同步数据源", failed["error_summary"])
        runs = store.list_runs(str(fresh))
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "failed")

    def test_invalid_template_sources_recorded_without_blocking_existing_sources(self):
        store.sync_template_sources(
            str(self.admin), "deepseek", sources.parse_template_sources(PRESETS[0]), now_iso=self.clock
        )
        bad_presets = [{
            "preset_id": "deepseek",
            "data_sources": [{
                "source_id": "bad", "kind": "price", "url": "http://public.example/pricing",
                "label": "坏来源", "enabled_by_default": True,
            }],
        }]
        self.fetch.pages[PRICE_URL] = "<html><body>price</body></html>"
        result = self.make_runner(presets=bad_presets).run_once()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["baseline_count"], 1)
        self.assertIn("deepseek:", result["error_summary"])
        self.assertIn("url 校验未通过", result["error_summary"])


class RunnerGuardAndPruneTests(RunnerTestBase):
    def test_single_flight_lock_busy(self):
        self.fetch.pages[PRICE_URL] = "<html><body>price</body></html>"
        runner = self.make_runner()
        self.assertTrue(runner_module._RUN_LOCK.acquire(blocking=False))
        try:
            busy = runner.run_once()
        finally:
            runner_module._RUN_LOCK.release()
        self.assertFalse(busy["ok"])
        self.assertEqual(busy["status"], "busy")
        self.assertEqual(busy["error"], "run_in_progress")
        self.assertEqual(self.fetch.calls, [])
        self.assertEqual(store.list_runs(str(self.admin)), [])
        normal = runner.run_once()
        self.assertTrue(normal["ok"], normal)

    def test_missing_storage_and_registry_fail_run_recorded(self):
        broken = Path(self.tmp.name) / "not-tracking.db"
        conn = sqlite3.connect(broken)
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
        conn.close()
        runner = TrackingRunner(
            str(broken), str(self.registry), presets=PRESETS, fetch=self.fetch,
            host_limiter=fetcher.HostRateLimiter(min_interval=0), now_fn=lambda: self.clock,
        )
        result = runner.run_once()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["error_summary"])
        self.assertEqual(self.fetch.calls, [])
        runner_missing_registry = TrackingRunner(
            str(self.admin), str(Path(self.tmp.name) / "no-registry.db"), presets=PRESETS,
            fetch=self.fetch, host_limiter=fetcher.HostRateLimiter(min_interval=0), now_fn=lambda: self.clock,
        )
        result2 = runner_missing_registry.run_once()
        self.assertFalse(result2["ok"])
        self.assertEqual(result2["status"], "failed")
        self.assertIn("登记库", result2["error_summary"])
        runs = store.list_runs(str(self.admin))
        self.assertEqual(runs[0]["status"], "failed")

    def test_prune_snapshots_keeps_latest_and_recent(self):
        def add_snapshot(source_id, fetched_at, text):
            return store.save_snapshot(
                str(self.admin), provider_id="deepseek", source_id=source_id, url=PRICE_URL,
                fetched_at=fetched_at, content_hash=common.sha256_hex(text), raw_hash=common.sha256_hex(text),
                http_status=200, content_type="text/plain", title="", text_content=text,
                raw_body=text.encode(), now_iso=fetched_at,
            )

        old_id = add_snapshot("pricing", "2025-01-01T00:00:00Z", "old")
        new_id = add_snapshot("pricing", "2026-12-01T00:00:00Z", "new")
        only_old_id = add_snapshot("models", "2025-01-02T00:00:00Z", "only old")
        deleted = store.prune_snapshots(str(self.admin), now_iso="2026-12-17T00:00:00Z", keep_days=180)
        self.assertEqual(deleted, 1)
        ids = {
            row[0]
            for row in sqlite3.connect(self.admin).execute("SELECT id FROM tracking_snapshots").fetchall()
        }
        self.assertNotIn(old_id, ids)
        self.assertIn(new_id, ids)
        self.assertIn(only_old_id, ids)


class GatewayPresetsTests(unittest.TestCase):
    def test_load_gateway_presets_ok_and_errors(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("authorization")))
            return httpx.Response(200, json={"presets": PRESETS}, headers={"content-type": "application/json"})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        secret = "gw-admin-secret-token"
        try:
            with mock.patch.dict(
                os.environ, {"GATEWAY_BASE_URL": "https://gw.example.test", "GATEWAY_ADMIN_TOKEN": secret}, clear=False
            ):
                presets = runner_module.load_gateway_presets(http_client=client)
        finally:
            client.close()
        self.assertEqual(presets, PRESETS)
        self.assertEqual(seen, [("https://gw.example.test/admin/presets", "Bearer " + secret)])
        for env, code in (
            ({"GATEWAY_BASE_URL": "https://gw.example.test", "GATEWAY_ADMIN_TOKEN": ""}, "gateway_admin_token_not_configured"),
        ):
            with mock.patch.dict(os.environ, env, clear=False):
                with self.assertRaises(RuntimeError) as ctx:
                    runner_module.load_gateway_presets()
                self.assertEqual(str(ctx.exception), code)
        cases = [
            (httpx.Response(503, json={"error": "down"}), "gateway_presets_http_503"),
            (httpx.Response(200, content=b"not json"), "gateway_presets_invalid_json"),
            (httpx.Response(200, json={"presets": "x"}), "gateway_presets_invalid_shape"),
        ]
        for response, fragment in cases:
            client = httpx.Client(transport=httpx.MockTransport(lambda request, response=response: response))
            try:
                with mock.patch.dict(
                    os.environ,
                    {"GATEWAY_BASE_URL": "https://gw.example.test", "GATEWAY_ADMIN_TOKEN": secret},
                    clear=False,
                ):
                    with self.assertRaises(RuntimeError) as ctx:
                        runner_module.load_gateway_presets(http_client=client)
                self.assertEqual(str(ctx.exception), fragment)
                self.assertNotIn(secret, str(ctx.exception))
            finally:
                client.close()

        def failing(request):
            raise httpx.ConnectError("down", request=request)

        client = httpx.Client(transport=httpx.MockTransport(failing))
        try:
            with mock.patch.dict(
                os.environ, {"GATEWAY_BASE_URL": "https://gw.example.test", "GATEWAY_ADMIN_TOKEN": secret}, clear=False
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    runner_module.load_gateway_presets(http_client=client)
            self.assertIn("gateway_unreachable:ConnectError", str(ctx.exception))
            self.assertNotIn(secret, str(ctx.exception))
        finally:
            client.close()


class StubRunner:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [{"ok": True, "status": "completed"}])

    def run_once(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.results) > 1:
            return self.results.pop(0)
        return self.results[0]


class SchedulerTests(unittest.TestCase):
    def test_env_defaults_parsing_and_validation(self):
        self.assertFalse(scheduler.tracking_enabled_from_env({}))
        self.assertFalse(scheduler.tracking_enabled_from_env({"TRACKING_ENABLED": "0"}))
        for value in ("1", "true", "TRUE", "yes", "on"):
            self.assertTrue(scheduler.tracking_enabled_from_env({"TRACKING_ENABLED": value}))
        self.assertEqual(scheduler.daily_at_from_env({}), "03:30")
        self.assertEqual(scheduler.daily_at_from_env({"TRACKING_DAILY_AT": "04:15"}), "04:15")
        self.assertEqual(scheduler.parse_daily_at("23:59"), (23, 59))
        for bad in ("24:00", "3:30", "03:60", "ab:cd", ""):
            with self.assertRaises(scheduler.TrackingConfigError):
                scheduler.parse_daily_at(bad)
        with self.assertRaises(scheduler.TrackingConfigError):
            scheduler.daily_at_from_env({"TRACKING_DAILY_AT": "bad"})

    def test_tick_respects_enabled_daily_time_offset_and_dedupes(self):
        stub = StubRunner()
        disabled = scheduler.TrackingScheduler(stub, env={})
        self.assertIsNone(disabled.tick(datetime(2026, 12, 16, 19, 30, tzinfo=timezone.utc)))
        self.assertEqual(stub.calls, [])
        enabled = scheduler.TrackingScheduler(
            stub, env={"TRACKING_ENABLED": "1", "TRACKING_DAILY_AT": "03:30"}, offset_minutes=480,
        )
        # 东八区 03:29 本地：还没到时间
        self.assertIsNone(enabled.tick(datetime(2026, 12, 16, 19, 29, tzinfo=timezone.utc)))
        self.assertEqual(stub.calls, [])
        # 东八区 03:30 本地：运行一次
        first = enabled.tick(datetime(2026, 12, 16, 19, 30, tzinfo=timezone.utc))
        self.assertTrue(first["ok"])
        self.assertEqual(stub.calls, [{"trigger": "daily", "triggered_by": "scheduler"}])
        # 同一天再次 tick 不重复
        self.assertIsNone(enabled.tick(datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)))
        self.assertEqual(len(stub.calls), 1)
        # 第二天到点再运行
        self.assertTrue(enabled.tick(datetime(2026, 12, 17, 19, 30, tzinfo=timezone.utc))["ok"])
        self.assertEqual(len(stub.calls), 2)
        # next_run_at 计算
        self.assertEqual(
            scheduler.next_daily_run_at(datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc), "03:30", 480),
            datetime(2026, 12, 16, 19, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_daily_run_at(datetime(2026, 12, 16, 19, 31, tzinfo=timezone.utc), "03:30", 480),
            datetime(2026, 12, 17, 19, 30, tzinfo=timezone.utc),
        )
        # UTC 偏移 0
        utc_scheduler = scheduler.TrackingScheduler(StubRunner(), enabled=True, daily_at="03:30", offset_minutes=0)
        self.assertIsNone(utc_scheduler.tick(datetime(2026, 12, 16, 3, 29, tzinfo=timezone.utc)))
        self.assertIsNotNone(utc_scheduler.tick(datetime(2026, 12, 16, 3, 30, tzinfo=timezone.utc)))

    def test_busy_does_not_consume_daily_slot(self):
        stub = StubRunner(results=[{"ok": False, "status": "busy"}, {"ok": True, "status": "completed"}])
        sched = scheduler.TrackingScheduler(stub, enabled=True, daily_at="03:30", offset_minutes=0)
        busy = sched.tick(datetime(2026, 12, 16, 3, 30, tzinfo=timezone.utc))
        self.assertEqual(busy["status"], "busy")
        self.assertEqual(len(stub.calls), 1)
        done = sched.tick(datetime(2026, 12, 16, 3, 31, tzinfo=timezone.utc))
        self.assertTrue(done["ok"])
        self.assertEqual(len(stub.calls), 2)
        self.assertIsNone(sched.tick(datetime(2026, 12, 16, 3, 32, tzinfo=timezone.utc)))
        self.assertEqual(len(stub.calls), 2)


if __name__ == "__main__":
    unittest.main()
