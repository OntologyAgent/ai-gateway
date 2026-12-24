"""M17.14：入驻任务自动重跑 worker、失败告警评估与重试上限测试。"""

from __future__ import annotations

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import server.main as admin_main
from server.onboarding import provisioning, retry_worker
from tests.backend.test_registration import (
    AsyncSuccessChangeFlow,
    FakeRunner,
    OnboardingFixture,
    StaticChangeFlow,
)


FAILURE_RESULT = {
    "ok": False,
    "status": "failed",
    "error": "identity_apply_failed",
    "retryable": True,
}


class RetryWorkerTickTests(OnboardingFixture, unittest.IsolatedAsyncioTestCase):
    def _plan(self, account_id: str = "u-new") -> dict:
        return provisioning.build_provision_plan(self.valid_policy(), account_id)

    async def _failed_job(
        self,
        source_id: str = "reg-1",
        *,
        retryable: bool = True,
        account_id: str = "u-new",
    ) -> dict:
        job, _ = self.store.get_or_create_onboarding_job(
            "registration", source_id, self._plan(account_id)
        )
        flow = StaticChangeFlow(result={**FAILURE_RESULT, "retryable": retryable})
        result = await provisioning.run_job(self.store, flow, job["id"])
        self.assertEqual(result["status"], "failed")
        return self.store.get_onboarding_job(job["id"])

    def _force_state(self, job_id: str, *, attempts: int, retryable: int, available_at: int) -> None:
        self.raw_exec(
            "UPDATE admin_onboarding_jobs SET status='failed', attempts=?, retryable=?, "
            "available_at=?, lease_until=NULL, updated_at=? WHERE id=?",
            (attempts, retryable, available_at, "2026-01-01T00:00:00Z", job_id),
        )

    async def test_due_failed_job_is_retried_and_applied(self):
        failed = await self._failed_job()
        self.assertEqual(failed["attempts"], 1)
        self.assertTrue(failed["retryable"])
        self.assertGreater(failed["available_at"], self.clock.now())

        runner = FakeRunner(self.keys_db)
        success = AsyncSuccessChangeFlow(runner)

        # 未到 available_at：不重跑。
        before_due = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=success, max_attempts=5
        )
        self.assertEqual(before_due["attempted"], 0)
        self.assertEqual(before_due["jobs"], [])
        self.assertEqual(runner.calls, [])
        stored = self.store.get_onboarding_job(failed["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["attempts"], 1)

        # 到点后自动恢复成功。
        self.clock.advance(failed["available_at"] - self.clock.now())
        due = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=success, max_attempts=5
        )
        self.assertEqual(due["attempted"], 1)
        self.assertEqual(due["applied"], 1)
        self.assertEqual(due["failed"], 0)
        self.assertEqual(due["jobs"], [{"job_id": failed["id"], "status": "applied"}])
        self.assertEqual(len(runner.calls), 1)
        stored = self.store.get_onboarding_job(failed["id"])
        self.assertEqual(stored["status"], "applied")
        self.assertEqual(stored["attempts"], 2)
        self.assertIsNone(stored["last_error"])
        org_rows = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id='u-new' AND organization_id='org-a'"
        )
        self.assertEqual(len(org_rows), 1)
        self.assertEqual(len(self.store.list_auth_events(event="onboarding_job_failed")), 1)
        self.assertEqual(len(self.store.list_auth_events(event="onboarding_job_applied")), 1)

        # 已 applied 的任务不会再次被挑选。
        again = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=success, max_attempts=5
        )
        self.assertEqual(again["attempted"], 0)
        self.assertEqual(len(runner.calls), 1)

    async def test_non_retryable_terminal_and_over_limit_jobs_are_untouched(self):
        now = self.clock.now()
        terminal = await self._failed_job("terminal", retryable=False)
        self.assertFalse(terminal["retryable"])
        self.assertEqual(terminal["available_at"], now)

        exhausted = await self._failed_job("exhausted")
        self._force_state(exhausted["id"], attempts=5, retryable=1, available_at=now)

        applied = await self._failed_job("applied-soon")
        # 构造一个 applied 终态（不满足重试条件）。
        self.raw_exec(
            "UPDATE admin_onboarding_jobs SET status='applied', retryable=1, available_at=? WHERE id=?",
            (now, applied["id"]),
        )

        runner = FakeRunner(self.keys_db)
        success = AsyncSuccessChangeFlow(runner)
        summary = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=success, max_attempts=5
        )
        self.assertEqual(summary["attempted"], 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.store.get_onboarding_job(terminal["id"])["status"], "failed")
        self.assertEqual(self.store.get_onboarding_job(exhausted["id"])["attempts"], 5)
        self.assertEqual(self.store.get_onboarding_job(applied["id"])["status"], "applied")

    async def test_last_attempt_failure_becomes_terminal_and_stops_looping(self):
        job = await self._failed_job("last-attempt")
        self._force_state(job["id"], attempts=4, retryable=1, available_at=self.clock.now())
        failing = StaticChangeFlow(result=FAILURE_RESULT)

        summary = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=failing, max_attempts=5
        )
        self.assertEqual(summary["attempted"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(failing.calls, 1)
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["attempts"], 5)
        self.assertFalse(stored["retryable"])
        self.assertEqual(stored["available_at"], self.clock.now())

        runner = FakeRunner(self.keys_db)
        success = AsyncSuccessChangeFlow(runner)
        self.clock.advance(10_000)
        again = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=success, max_attempts=5
        )
        self.assertEqual(again["attempted"], 0)
        self.assertEqual(runner.calls, [])

    async def test_retryable_failure_schedules_backoff_without_looping_before_due(self):
        job = await self._failed_job("backoff")
        self._force_state(job["id"], attempts=1, retryable=1, available_at=self.clock.now())
        failing = StaticChangeFlow(result=FAILURE_RESULT)

        summary = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=failing, max_attempts=5
        )
        self.assertEqual(summary["failed"], 1)
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["attempts"], 2)
        self.assertTrue(stored["retryable"])
        self.assertGreater(stored["available_at"], self.clock.now())

        runner = FakeRunner(self.keys_db)
        success = AsyncSuccessChangeFlow(runner)
        before_due = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=success, max_attempts=5
        )
        self.assertEqual(before_due["attempted"], 0)
        self.assertEqual(runner.calls, [])

    async def test_batch_limit_caps_jobs_per_tick(self):
        now = self.clock.now()
        jobs = []
        for index in range(3):
            job = await self._failed_job(f"batch-{index}")
            self._force_state(job["id"], attempts=1, retryable=1, available_at=now)
            jobs.append(job)
        failing = StaticChangeFlow(result=FAILURE_RESULT)
        summary = await retry_worker.run_retry_tick(
            self.store, main=self.main, change_flow_module=failing, max_attempts=5, limit=2
        )
        self.assertEqual(summary["attempted"], 2)
        self.assertEqual(failing.calls, 2)

    async def test_missing_store_returns_empty_summary(self):
        summary = await retry_worker.run_retry_tick(None)
        self.assertEqual(
            summary, {"attempted": 0, "applied": 0, "failed": 0, "pending": 0, "jobs": []}
        )


class RetryAlertEvaluationTests(OnboardingFixture, unittest.IsolatedAsyncioTestCase):
    async def _job(self, source_id: str) -> dict:
        plan = provisioning.build_provision_plan(self.valid_policy(), "u-new")
        job, _ = self.store.get_or_create_onboarding_job("registration", source_id, plan)
        return job

    async def test_mark_failed_evaluates_alerts_with_main(self):
        job = await self._job("alert-1")
        failing = StaticChangeFlow(result=FAILURE_RESULT)
        with mock.patch("server.system.alerts.evaluate_all") as evaluate:
            result = await provisioning.run_job(
                self.store, failing, job["id"], main=self.main
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(evaluate.call_count, 1)
        self.assertIs(evaluate.call_args.args[0], self.main)

    async def test_mark_failed_swallows_alert_evaluation_errors(self):
        job = await self._job("alert-2")
        failing = StaticChangeFlow(result=FAILURE_RESULT)
        with mock.patch(
            "server.system.alerts.evaluate_all", side_effect=RuntimeError("alerts down")
        ):
            result = await provisioning.run_job(
                self.store, failing, job["id"], main=self.main
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertTrue(stored["retryable"])

    async def test_mark_failed_silent_when_alerts_tables_missing(self):
        job = await self._job("alert-3")
        failing = StaticChangeFlow(result=FAILURE_RESULT)
        bare_main = SimpleNamespace(ADMIN_DB=self.admin_db)
        result = await provisioning.run_job(
            self.store, failing, job["id"], main=bare_main
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.store.get_onboarding_job(job["id"])["status"], "failed")

    async def test_worker_tick_evaluates_alerts_after_failed_retry(self):
        job = await self._job("alert-4")
        flow = StaticChangeFlow(result=FAILURE_RESULT)
        await provisioning.run_job(self.store, flow, job["id"], main=self.main)
        self.assertTrue(self.store.get_onboarding_job(job["id"])["retryable"])
        self.clock.advance(provisioning.RETRY_BASE_SECONDS)

        with mock.patch("server.system.alerts.evaluate_all") as evaluate:
            summary = await retry_worker.run_retry_tick(
                self.store, main=self.main, change_flow_module=flow, max_attempts=5
            )
        self.assertEqual(summary["attempted"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertGreaterEqual(evaluate.call_count, 1)
        self.assertTrue(all(call.args[0] is self.main for call in evaluate.call_args_list))

    async def test_worker_tick_swallows_alert_errors(self):
        job = await self._job("alert-5")
        flow = StaticChangeFlow(result=FAILURE_RESULT)
        await provisioning.run_job(self.store, flow, job["id"], main=self.main)
        self.clock.advance(provisioning.RETRY_BASE_SECONDS)
        with mock.patch(
            "server.system.alerts.evaluate_all", side_effect=RuntimeError("alerts down")
        ):
            summary = await retry_worker.run_retry_tick(
                self.store, main=self.main, change_flow_module=flow, max_attempts=5
            )
        self.assertEqual(summary["attempted"], 1)
        self.assertEqual(summary["failed"], 1)


class RetryWorkerConfigTests(unittest.TestCase):
    def test_max_job_attempts_env_and_clamp(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(provisioning.MAX_JOB_ATTEMPTS_ENV, None)
            self.assertEqual(provisioning.max_job_attempts(), 5)
        cases = [("0", 1), ("-3", 1), ("99", 50), ("abc", 5), (" 3 ", 3), ("5", 5)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with mock.patch.dict(
                    os.environ, {provisioning.MAX_JOB_ATTEMPTS_ENV: raw}, clear=False
                ):
                    self.assertEqual(provisioning.max_job_attempts(), expected)

    def test_retry_interval_env_and_clamp(self):
        self.assertEqual(retry_worker.poll_interval_seconds({}), 15.0)
        self.assertEqual(
            retry_worker.poll_interval_seconds({"ONBOARDING_RETRY_INTERVAL_SECONDS": "abc"}), 15.0
        )
        self.assertEqual(
            retry_worker.poll_interval_seconds({"ONBOARDING_RETRY_INTERVAL_SECONDS": "0"}), 15.0
        )
        self.assertEqual(
            retry_worker.poll_interval_seconds({"ONBOARDING_RETRY_INTERVAL_SECONDS": "-1"}), 15.0
        )
        self.assertEqual(
            retry_worker.poll_interval_seconds({"ONBOARDING_RETRY_INTERVAL_SECONDS": "0.001"}), 0.05
        )
        self.assertEqual(
            retry_worker.poll_interval_seconds({"ONBOARDING_RETRY_INTERVAL_SECONDS": "99999"}),
            3600.0,
        )
        self.assertEqual(
            retry_worker.poll_interval_seconds({"ONBOARDING_RETRY_INTERVAL_SECONDS": " 2.5 "}),
            2.5,
        )

    def test_start_and_stop_worker_lifecycle(self):
        retry_worker.stop_worker()
        try:
            self.assertFalse(retry_worker.worker_running())
            started = retry_worker.start_worker(store_provider=lambda: None, poll_interval=0.05)
            self.assertTrue(started)
            self.assertTrue(retry_worker.worker_running())
            self.assertFalse(
                retry_worker.start_worker(store_provider=lambda: None, poll_interval=0.05)
            )
        finally:
            retry_worker.stop_worker()
        self.assertFalse(retry_worker.worker_running())

    def test_worker_thread_retries_due_job(self):
        """线程版冒烟：启动后自动跑一轮 due 任务并成功。"""
        fixture = OnboardingFixture()
        fixture.setUp()
        try:
            plan = provisioning.build_provision_plan(fixture.valid_policy(), "u-new")
            job, _ = fixture.store.get_or_create_onboarding_job("registration", "thread-1", plan)
            fixture.raw_exec(
                "UPDATE admin_onboarding_jobs SET status='failed', attempts=1, retryable=1, "
                "available_at=?, last_error='provisioning_apply_failed', updated_at=? WHERE id=?",
                (fixture.clock.now(), "2026-01-01T00:00:00Z", job["id"]),
            )
            runner = FakeRunner(fixture.keys_db)
            retry_worker.stop_worker()
            started = retry_worker.start_worker(
                store_provider=lambda: fixture.store,
                main_provider=lambda: fixture.main,
                poll_interval=0.05,
                runner=runner,
            )
            self.assertTrue(started)
            import time

            deadline = time.time() + 3.0
            while time.time() < deadline:
                if fixture.store.get_onboarding_job(job["id"])["status"] == "applied":
                    break
                time.sleep(0.02)
            self.assertEqual(fixture.store.get_onboarding_job(job["id"])["status"], "applied")
            self.assertEqual(len(runner.calls), 1)
        finally:
            retry_worker.stop_worker()
            fixture.tearDown()


class RetryWorkerLifecycleTests(unittest.TestCase):
    def _lifespan(self):
        async def run():
            async with admin_main.app.router.lifespan_context(admin_main.app):
                pass

        return run()

    def test_startup_respects_disable_flag(self):
        env = {
            "ADMIN_MAIL_WORKER_DISABLED": "1",
            "ONBOARDING_RETRY_WORKER_DISABLED": "1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(admin_main.onboarding_mail, "start_worker") as mail_start, \
                    mock.patch.object(admin_main.onboarding_mail, "stop_worker") as mail_stop, \
                    mock.patch.object(admin_main.onboarding_retry, "start_worker") as retry_start, \
                    mock.patch.object(admin_main.onboarding_retry, "stop_worker") as retry_stop:
                asyncio.run(self._lifespan())
                mail_start.assert_not_called()
                mail_stop.assert_called_once()
                retry_start.assert_not_called()
                retry_stop.assert_called_once()

    def test_startup_starts_and_shutdown_stops_retry_worker(self):
        env = {
            "ADMIN_MAIL_WORKER_DISABLED": "1",
            "ONBOARDING_RETRY_WORKER_DISABLED": "0",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(admin_main.onboarding_mail, "start_worker"), \
                    mock.patch.object(admin_main.onboarding_mail, "stop_worker"), \
                    mock.patch.object(
                        admin_main.onboarding_retry, "start_worker", return_value=True
                    ) as retry_start, \
                    mock.patch.object(admin_main.onboarding_retry, "stop_worker") as retry_stop:
                asyncio.run(self._lifespan())
                retry_start.assert_called_once()
                kwargs = retry_start.call_args.kwargs
                self.assertIn("store_provider", kwargs)
                self.assertIn("main_provider", kwargs)
                self.assertTrue(callable(kwargs["store_provider"]))
                self.assertTrue(callable(kwargs["main_provider"]))
                retry_stop.assert_called_once()

    def test_startup_isolates_retry_worker_start_failure(self):
        env = {
            "ADMIN_MAIL_WORKER_DISABLED": "1",
            "ONBOARDING_RETRY_WORKER_DISABLED": "0",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(admin_main.onboarding_mail, "start_worker"), \
                    mock.patch.object(admin_main.onboarding_mail, "stop_worker"), \
                    mock.patch.object(
                        admin_main.onboarding_retry,
                        "start_worker",
                        side_effect=RuntimeError("boom"),
                    ) as retry_start, \
                    mock.patch.object(admin_main.onboarding_retry, "stop_worker") as retry_stop:
                asyncio.run(self._lifespan())
                retry_start.assert_called_once()
                retry_stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
