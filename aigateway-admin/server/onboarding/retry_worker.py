"""入驻开通任务自动重跑 worker（M17.14）。

- 只挑选 `status='failed'`、`retryable=1`、`attempts < 上限` 且 `available_at <= now`
  的任务；终态、不可重试、未到点或超上限的任务不动。
- 每次 tick 重置为 pending 后立即执行 `provisioning.run_job`，失败时沿用
  `provisioning._mark_failed` 的退避、重试上限与告警评估语义。
- 后台线程生命周期与 mail worker 一致；测试可直接调用 `run_retry_tick` 做确定性验证。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable, Mapping
from typing import Any

from server.onboarding import provisioning

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 15.0
RETRY_BATCH_LIMIT = 20

_WORKER_LOCK = threading.Lock()
_WORKER_THREAD: threading.Thread | None = None
_WORKER_STOP: threading.Event | None = None


def poll_interval_seconds(env: Mapping[str, Any] | None = None) -> float:
    source = os.environ if env is None else env
    raw = source.get("ONBOARDING_RETRY_INTERVAL_SECONDS", "")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return POLL_INTERVAL_SECONDS
    if value <= 0:
        return POLL_INTERVAL_SECONDS
    return max(0.05, min(value, 3600.0))


def _result_state(result: Any) -> str:
    status = result.get("status") if isinstance(result, Mapping) else None
    if status == "applied":
        return "applied"
    if status == "failed":
        return "failed"
    return "pending"


async def run_retry_tick(
    store: Any,
    *,
    main: Any = None,
    change_flow_module: Any = None,
    runner: Any = None,
    max_attempts: int | None = None,
    limit: int = RETRY_BATCH_LIMIT,
) -> dict[str, Any]:
    """执行一轮自动重跑：返回 attempted/applied/failed/pending 与逐任务结果。"""
    summary: dict[str, Any] = {
        "attempted": 0,
        "applied": 0,
        "failed": 0,
        "pending": 0,
        "jobs": [],
    }
    if store is None:
        return summary
    attempts_limit = (
        provisioning.max_job_attempts() if max_attempts is None else max(1, int(max_attempts))
    )
    try:
        now = store.now()
        due_jobs = store.list_due_failed_onboarding_jobs(
            now, max_attempts=attempts_limit, limit=limit,
        )
    except Exception as exc:  # noqa: BLE001 - 查询失败只记录类型，不打断 worker
        logger.warning("onboarding retry worker query failed: %s", type(exc).__name__)
        return summary
    for job in due_jobs:
        job_id = job.get("id") if isinstance(job, Mapping) else None
        if not isinstance(job_id, str) or not job_id:
            continue
        try:
            reset = store.reset_failed_onboarding_job(job_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("onboarding retry worker reset failed: %s", type(exc).__name__)
            reset = False
        if not reset:
            continue
        summary["attempted"] += 1
        try:
            result = await provisioning.run_job(
                store, change_flow_module, job_id, runner=runner, main=main,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("onboarding retry worker run failed: %s", type(exc).__name__)
            result = {"status": "failed", "ok": False, "error": provisioning.ERROR_INTERNAL}
        state = _result_state(result)
        if state == "applied":
            summary["applied"] += 1
        elif state == "failed":
            summary["failed"] += 1
            provisioning._evaluate_alerts(main)
        else:
            summary["pending"] += 1
        summary["jobs"].append({"job_id": job_id, "status": state})
    return summary


def _resolve_worker_store(target: Any, store_provider: Callable[[], Any] | None) -> Any | None:
    if store_provider is not None:
        return store_provider()
    if target is not None and hasattr(target, "list_due_failed_onboarding_jobs"):
        return target
    if callable(target):
        return target()
    if target is not None:
        admin_db = getattr(target, "ADMIN_DB", None)
        if not admin_db:
            try:
                raw = target._get_auth_store()
            except Exception:  # noqa: BLE001
                raw = None
            admin_db = getattr(raw, "path", None) or admin_db
        if admin_db:
            from server.onboarding import mail

            return mail.onboarding_store_for(None, str(admin_db))
    return None


def worker_running() -> bool:
    thread = _WORKER_THREAD
    return bool(thread is not None and thread.is_alive())


def start_worker(
    target: Any = None,
    *,
    store_provider: Callable[[], Any] | None = None,
    main_provider: Callable[[], Any] | None = None,
    poll_interval: float | None = None,
    env: Mapping[str, Any] | None = None,
    runner: Any = None,
) -> bool:
    """启动后台自动重跑线程；已运行时幂等返回 False。"""
    global _WORKER_THREAD, _WORKER_STOP
    interval = poll_interval if poll_interval is not None else poll_interval_seconds(env)
    with _WORKER_LOCK:
        if worker_running():
            return False
        stop_event = threading.Event()
        _WORKER_STOP = stop_event

        def loop() -> None:
            while not stop_event.is_set():
                try:
                    store = _resolve_worker_store(target, store_provider)
                    if store is None:
                        stop_event.wait(interval)
                        continue
                    main = main_provider() if main_provider is not None else target
                    if main is not None and not hasattr(main, "ADMIN_DB"):
                        main = None
                    result = asyncio.run(run_retry_tick(store, main=main, runner=runner))
                    if not result.get("attempted"):
                        stop_event.wait(interval)
                except Exception as exc:  # noqa: BLE001 - worker 不崩溃、不泄露细节
                    logger.warning("onboarding retry worker iteration failed: %s", type(exc).__name__)
                    stop_event.wait(interval)

        thread = threading.Thread(target=loop, name="admin-onboarding-retry-worker", daemon=True)
        _WORKER_THREAD = thread
        thread.start()
        return True


def stop_worker(timeout: float = 5.0) -> None:
    global _WORKER_THREAD, _WORKER_STOP
    with _WORKER_LOCK:
        thread = _WORKER_THREAD
        stop_event = _WORKER_STOP
        _WORKER_STOP = None
        if stop_event is not None:
            stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=timeout)
    with _WORKER_LOCK:
        if _WORKER_THREAD is thread and (thread is None or not thread.is_alive()):
            _WORKER_THREAD = None
