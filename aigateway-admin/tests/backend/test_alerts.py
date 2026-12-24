"""M15.10 / M17.14 告警规则测试：入驻任务失败、上游跟踪失败/解析失败/分析不可用。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from server.auth.store import AuthStore
from server.system import alerts
from server.tracking import lifecycle
from server.tracking import store as tracking_store


class AlertRuleBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.admin_db = str(self.dir / "admin.db")
        AuthStore(self.admin_db).initialize()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def fake_main(self):
        return SimpleNamespace(
            ADMIN_DB=self.admin_db,
            REGISTRY_DB="",
            KEYS_DB="",
            USAGE_DB="",
            GATEWAY_ADMIN_TOKEN="",
            GATEWAY_BASE_URL="http://127.0.0.1:9",
        )

    def events(self, kind: str) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT * FROM alert_events WHERE kind=? ORDER BY id", (kind,)
            ).fetchall()
        finally:
            conn.close()

    def add_failed_item(self, run_id: str, started_at: str, *, source_id: str = "pricing",
                        provider_id: str = "deepseek", error: str = "http_error: 503",
                        status: str = "failed") -> None:
        tracking_store.create_run(
            self.admin_db, run_id, trigger="scheduled", triggered_by="system",
            now_iso=started_at, provider_count=1, source_count=1,
        )
        tracking_store.add_run_item(
            self.admin_db, run_id, provider_id, source_id,
            status=status, http_status=503, error=error if status == "failed" else None,
        )
        tracking_store.finish_run(
            self.admin_db, run_id, status="completed", changed_count=0,
            failed_count=1 if status == "failed" else 0, analysis_mode=None,
            error_summary=None, now_iso=started_at,
        )

    def set_rule_config(self, rule_id: str, config: dict) -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(
                "UPDATE alert_rules SET config_json=? WHERE id=?",
                (json.dumps(config, ensure_ascii=False), rule_id),
            )
            conn.commit()
        finally:
            conn.close()


class RuleConfigTests(AlertRuleBase):
    def test_rule_kinds_defaults_and_validation(self) -> None:
        self.assertIn("onboarding_failure", alerts.RULE_KINDS)
        self.assertIn("tracking_failure", alerts.RULE_KINDS)
        self.assertIn("onboarding-default", {item[0] for item in alerts.DEFAULT_RULES})
        self.assertIn("tracking-default", {item[0] for item in alerts.DEFAULT_RULES})
        self.assertEqual(alerts.DEFAULT_CONFIGS["tracking_failure"]["consecutive_failures"], 3)
        self.assertEqual(alerts.DEFAULT_CONFIGS["tracking_failure"]["analysis_unavailable"], 3)

        good_onboarding = {
            "id": "ob-rule", "kind": "onboarding_failure", "name": "入驻失败",
            "config": {"enabled": True, "thresholds": {"attempts": 2}},
        }
        self.assertIsNone(alerts.validate_rule_payload(good_onboarding, set()))
        good_list = {**good_onboarding, "config": {"thresholds": [1, 3]}}
        self.assertIsNone(alerts.validate_rule_payload(good_list, set()))
        bad_attempts = {**good_onboarding, "config": {"thresholds": {"attempts": 0}}}
        self.assertIn("attempts", alerts.validate_rule_payload(bad_attempts, set()) or "")
        bad_enabled = {**good_onboarding, "config": {"enabled": "yes"}}
        self.assertIn("enabled", alerts.validate_rule_payload(bad_enabled, set()) or "")

        good_tracking = {
            "id": "tr-rule", "kind": "tracking_failure", "name": "跟踪失败",
            "config": {"enabled": True, "consecutive_failures": 2, "parse_failures": 1, "analysis_unavailable": 4},
        }
        self.assertIsNone(alerts.validate_rule_payload(good_tracking, set()))
        for field in ("consecutive_failures", "parse_failures", "analysis_unavailable"):
            bad = {**good_tracking, "config": {field: 0}}
            self.assertIn(field, alerts.validate_rule_payload(bad, set()) or "")
            bad_bool = {**good_tracking, "config": {field: True}}
            self.assertIn(field, alerts.validate_rule_payload(bad_bool, set()) or "")


class OnboardingFailureAlertTests(AlertRuleBase):
    def insert_job(self, job_id: str, *, attempts: int = 1, status: str = "failed",
                   last_error: str = "smtp failed for user@example.com password=super-secret",
                   updated_at: str = "2026-12-20T01:00:00Z") -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(
                "INSERT INTO admin_onboarding_jobs (id, source_kind, source_id, idempotency_key, payload_json,"
                " status, attempts, last_error, available_at, lease_until, created_at, updated_at, applied_at, retryable)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id, "registration", "reg-" + job_id, "idem-" + job_id,
                    json.dumps({"email": "hidden@example.com", "token": "tok_123456"}),
                    status, attempts, last_error, 0, None, updated_at, updated_at, None, 1,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def test_failed_job_emits_alert_once_and_redacts_secrets(self) -> None:
        self.insert_job("job-1")
        result = alerts.evaluate_all(self.fake_main())
        self.assertNotIn("error", result)
        events = self.events("onboarding_failure")
        self.assertEqual(len(events), 1)
        row = events[0]
        detail = json.loads(row["detail_json"])
        self.assertEqual(detail["job_id"], "job-1")
        self.assertEqual(detail["attempts"], 1)
        self.assertEqual(detail["source_kind"], "registration")
        self.assertNotIn("payload_json", detail)
        blob = row["detail_json"]
        for marker in ("super-secret", "user@example.com", "hidden@example.com", "tok_123456"):
            self.assertNotIn(marker, blob)
        self.assertIn("[已脱敏", blob)

        # 同一 job 同一 attempts/updated_at 再次评估不重复
        again = alerts.evaluate_all(self.fake_main())
        self.assertEqual(self.events("onboarding_failure"), [row])
        self.assertFalse(any(item["kind"] == "onboarding_failure" for item in again["created"]))

        # attempts 增加（updated_at 变化）后产生新事件
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(
                "UPDATE admin_onboarding_jobs SET attempts=2, updated_at=? WHERE id='job-1'",
                ("2026-12-20T02:00:00Z",),
            )
            conn.commit()
        finally:
            conn.close()
        alerts.evaluate_all(self.fake_main())
        self.assertEqual(len(self.events("onboarding_failure")), 2)

    def test_rule_threshold_override_and_non_failed_jobs_ignored(self) -> None:
        self.insert_job("job-2", attempts=1)
        self.insert_job("job-applied", attempts=5, status="applied")
        alerts.evaluate_all(self.fake_main())
        self.assertEqual(len(self.events("onboarding_failure")), 1)
        # 规则阈值改为 3：同一 job 仍只尝试 1 次时不再告警
        self.set_rule_config("onboarding-default", {"enabled": True, "thresholds": {"attempts": 3}})
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute("DELETE FROM alert_events")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(alerts.evaluate_all(self.fake_main())["created"], [])
        self.assertEqual(self.events("onboarding_failure"), [])
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute("UPDATE admin_onboarding_jobs SET attempts=3 WHERE id='job-2'")
            conn.commit()
        finally:
            conn.close()
        alerts.evaluate_all(self.fake_main())
        events = self.events("onboarding_failure")
        self.assertEqual(len(events), 1)
        detail = json.loads(events[0]["detail_json"])
        self.assertEqual(detail["job_id"], "job-2")
        self.assertEqual(detail["attempts"], 3)
        self.assertEqual(detail["threshold"], 3)


class TrackingFailureAlertTests(AlertRuleBase):
    def test_consecutive_failures_dedupe_and_reset_after_success(self) -> None:
        self.add_failed_item("tr_1", "2026-12-20T01:00:00Z")
        self.add_failed_item("tr_2", "2026-12-20T02:00:00Z")
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(self.events("tracking_failure"), [])
        self.add_failed_item("tr_3", "2026-12-20T03:00:00Z")
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        events = self.events("tracking_failure")
        self.assertEqual(len(events), 1)
        detail = json.loads(events[0]["detail_json"])
        self.assertEqual(detail["metric"], "consecutive_failures")
        self.assertEqual(detail["provider_id"], "deepseek")
        self.assertEqual(detail["source_id"], "pricing")
        self.assertEqual(detail["consecutive_failures"], 3)
        self.assertEqual(detail["threshold"], 3)
        # 同一条连续失败再次评估不重复
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(len(self.events("tracking_failure")), 1)
        # 连续失败继续增长（同一 streak）仍不重复
        self.add_failed_item("tr_4", "2026-12-20T04:00:00Z")
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(len(self.events("tracking_failure")), 1)
        # 成功一次打断连续计数；之后再来 3 次失败产生新事件
        self.add_failed_item("tr_5", "2026-12-20T05:00:00Z", status="unchanged")
        for idx, hour in enumerate((6, 7, 8), start=6):
            self.add_failed_item(f"tr_{idx}", f"2026-12-20T0{hour}:00:00Z")
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        events = self.events("tracking_failure")
        self.assertEqual(len(events), 2)
        self.assertEqual(json.loads(events[1]["detail_json"])["consecutive_failures"], 3)

    def test_parse_failure_threshold_and_error_redaction(self) -> None:
        self.add_failed_item(
            "tr_p1", "2026-12-20T01:00:00Z", source_id="news",
            error="parse_error: bad html token=parse-secret user@example.com",
        )
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        events = self.events("tracking_failure")
        self.assertEqual(len(events), 1)
        detail = json.loads(events[0]["detail_json"])
        self.assertEqual(detail["metric"], "parse_failure")
        self.assertEqual(detail["source_id"], "news")
        self.assertEqual(detail["parse_failures"], 1)
        blob = events[0]["detail_json"]
        self.assertNotIn("parse-secret", blob)
        self.assertNotIn("user@example.com", blob)
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(len(self.events("tracking_failure")), 1)

    def test_rule_override_thresholds(self) -> None:
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.set_rule_config(
            "tracking-default",
            {"enabled": True, "consecutive_failures": 2, "parse_failures": 2, "analysis_unavailable": 2},
        )
        self.add_failed_item("tr_a", "2026-12-20T01:00:00Z")
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(self.events("tracking_failure"), [])
        self.add_failed_item("tr_b", "2026-12-20T02:00:00Z")
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        events = self.events("tracking_failure")
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]["detail_json"])["threshold"], 2)
        # 一条解析失败未达到覆盖后的阈值 2
        self.add_failed_item(
            "tr_c", "2026-12-20T03:00:00Z", source_id="news",
            error="unsupported_content: application/pdf",
        )
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        metrics = [json.loads(row["detail_json"])["metric"] for row in self.events("tracking_failure")]
        self.assertEqual(metrics.count("parse_failure"), 0)

    def test_analysis_unavailable_consecutive_streak(self) -> None:
        for idx in range(2):
            tracking_store.record_event(
                self.admin_db, "analysis_unavailable",
                detail={
                    "provider_id": "deepseek", "source_id": "pricing",
                    "run_id": f"tr_a{idx}", "analysis_mode": "rule",
                    "fallback_reason": "model_call_failed: secret-token=xyz",
                },
                now_iso=f"2026-12-20T0{idx + 1}:00:00Z",
            )
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(self.events("tracking_failure"), [])
        tracking_store.record_event(
            self.admin_db, "analysis_unavailable",
            detail={
                "provider_id": "deepseek", "source_id": "pricing",
                "run_id": "tr_a2", "analysis_mode": "rule",
                "fallback_reason": "model_not_configured",
            },
            now_iso="2026-12-20T03:00:00Z",
        )
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        events = self.events("tracking_failure")
        self.assertEqual(len(events), 1)
        detail = json.loads(events[0]["detail_json"])
        self.assertEqual(detail["metric"], "analysis_unavailable")
        self.assertEqual(detail["analysis_unavailable"], 3)
        self.assertNotIn("xyz", events[0]["detail_json"])
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(len(self.events("tracking_failure")), 1)
        # LLM 分析恢复打断连续计数
        tracking_store.record_event(
            self.admin_db, "analysis_llm",
            detail={"provider_id": "deepseek", "source_id": "pricing", "run_id": "tr_a3", "analysis_mode": "llm"},
            now_iso="2026-12-20T04:00:00Z",
        )
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(len(self.events("tracking_failure")), 1)
        for idx in range(3):
            tracking_store.record_event(
                self.admin_db, "analysis_unavailable",
                detail={"provider_id": "deepseek", "source_id": "pricing", "run_id": f"tr_b{idx}", "analysis_mode": "rule"},
                now_iso=f"2026-12-20T0{idx + 5}:00:00Z",
            )
        alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertEqual(len(self.events("tracking_failure")), 2)

    def test_missing_tables_silent(self) -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            for table in (
                "tracking_run_items", "tracking_runs", "tracking_events",
                "admin_onboarding_jobs", "admin_onboarding_job_logs",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.commit()
        finally:
            conn.close()
        result = alerts.evaluate_all(self.fake_main())
        self.assertNotIn("error", result)
        self.assertEqual(self.events("tracking_failure"), [])
        self.assertEqual(self.events("onboarding_failure"), [])

    def test_only_kinds_skips_other_rules_and_rule_disabled(self) -> None:
        self.add_failed_item("tr_1", "2026-12-20T01:00:00Z")
        self.add_failed_item("tr_2", "2026-12-20T02:00:00Z")
        self.add_failed_item("tr_3", "2026-12-20T03:00:00Z")
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(
                "INSERT INTO admin_onboarding_jobs (id, source_kind, source_id, idempotency_key, payload_json,"
                " status, attempts, last_error, available_at, created_at, updated_at)"
                " VALUES ('job-x','registration','reg-x','idem-x','{}','failed',1,NULL,0,'2026-12-20T00:00:00Z','2026-12-20T00:00:00Z')"
            )
            conn.commit()
        finally:
            conn.close()
        result = alerts.evaluate_all(self.fake_main(), only_kinds=("tracking_failure",))
        self.assertFalse(any(item["kind"] == "onboarding_failure" for item in result["created"]))
        self.assertEqual(len(self.events("tracking_failure")), 1)
        self.assertEqual(self.events("onboarding_failure"), [])


class LifecycleWiringTests(AlertRuleBase):
    def test_tracking_notifier_triggers_evaluation_best_effort(self) -> None:
        from server import main as main_module

        self.add_failed_item("tr_1", "2026-12-20T01:00:00Z")
        self.add_failed_item("tr_2", "2026-12-20T02:00:00Z")
        self.add_failed_item("tr_3", "2026-12-20T03:00:00Z")
        fake = self.fake_main()
        with mock.patch.object(main_module, "ADMIN_DB", fake.ADMIN_DB), \
                mock.patch.object(main_module, "REGISTRY_DB", fake.REGISTRY_DB), \
                mock.patch.object(main_module, "KEYS_DB", fake.KEYS_DB), \
                mock.patch.object(main_module, "USAGE_DB", fake.USAGE_DB), \
                mock.patch.object(main_module, "logger", mock.Mock()):
            lifecycle._tracking_notify("source_failure_alert", {"provider_id": "deepseek", "source_id": "pricing", "code": "http_error", "failure_streak": 3})
        events = self.events("tracking_failure")
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]["detail_json"])["metric"], "consecutive_failures")

    def test_notifier_evaluation_failure_does_not_raise(self) -> None:
        from server import main as main_module

        with mock.patch.object(main_module, "logger", mock.Mock()), \
                mock.patch("server.system.alerts.evaluate_all", side_effect=RuntimeError("boom")):
            lifecycle._tracking_notify("source_failure_alert", {"provider_id": "p", "source_id": "s"})
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
