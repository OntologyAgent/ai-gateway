"""上游动态跟踪调度生命周期（从 main.py 迁出：env/runner/调度循环/启停与全局状态）。

配置（ADMIN_DB / REGISTRY_DB / logger / usage_summary 助手 / tracking_* 服务）与互相调用
每次经 server.main 动态解析，保持测试对 main.* 的 patch 生效；startup/shutdown 事件注册留在 main。
"""

from __future__ import annotations

import asyncio
import os

_TRACKING_SCHEDULER_TASK: asyncio.Task | None = None
_TRACKING_SCHEDULER_STOP: asyncio.Event | None = None


def _main():
    from server import main

    return main


def _tracking_env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _tracking_allow_loopback() -> bool:
    main = _main()
    return main._tracking_env_flag("TRACKING_ALLOW_LOOPBACK")


def tracking_timezone_offset_minutes() -> int:
    """调度时区复用统计时区设置；未配置或值非法时按设计缺省东八区（+480）。"""
    main = _main()
    raw = main.registry_day_offset_raw(main.REGISTRY_DB)
    parsed = main.parse_offset_minutes(raw) if raw is not None else None
    return parsed if parsed is not None else 480


def _evaluate_tracking_alerts(main) -> None:
    """告警评估是 best-effort：任何异常都不能阻塞抓取与运行记录。"""
    try:
        from server.system import alerts as alerts_service

        alerts_service.evaluate_all(main, only_kinds=("tracking_failure",))
    except Exception as exc:  # noqa: BLE001
        main.logger.warning("tracking alert evaluation failed error=%s", type(exc).__name__)


def _tracking_notify(event: str, detail: dict) -> None:
    main = _main()
    main.logger.warning(
        "tracking alert event=%s provider=%s source=%s code=%s streak=%s",
        event,
        detail.get("provider_id"),
        detail.get("source_id"),
        detail.get("code"),
        detail.get("failure_streak"),
    )
    if event in ("source_failure_alert", "source_parse_failed", "analysis_unavailable"):
        _evaluate_tracking_alerts(main)


def _tracking_run_finished(main, result: dict) -> None:
    if result.get("failed_count") or result.get("changed_count"):
        _evaluate_tracking_alerts(main)


def _build_tracking_runner() -> main.tracking_runner_service.TrackingRunner:
    main = _main()
    return main.tracking_runner_service.TrackingRunner(
        main.ADMIN_DB,
        main.REGISTRY_DB,
        allow_loopback=main._tracking_allow_loopback(),
        notifier=main._tracking_notify,
        on_run_finished=lambda result: _tracking_run_finished(main, result),
    )


async def _tracking_scheduler_loop(
    stop_event: asyncio.Event,
    runner: main.tracking_runner_service.TrackingRunner,
    *,
    daily_at: str,
    offset_minutes: int,
    interval_seconds: float,
) -> None:
    main = _main()
    scheduler = main.tracking_scheduler_service.TrackingScheduler(
        runner, enabled=True, daily_at=daily_at, offset_minutes=offset_minutes
    )
    while not stop_event.is_set():
        try:
            result = await asyncio.to_thread(scheduler.tick)
            if result is not None:
                main.logger.info(
                    "tracking.daily run_id=%s status=%s changed=%s failed=%s",
                    result.get("run_id"), result.get("status"),
                    result.get("changed_count"), result.get("failed_count"),
                )
        except Exception as exc:  # noqa: BLE001
            main.logger.warning("tracking.scheduler tick failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue


async def start_tracking_scheduler(
    runner: main.tracking_runner_service.TrackingRunner | None = None,
    *,
    interval_seconds: float = 30.0,
) -> bool:
    """按 TRACKING_ENABLED 启动每日调度后台任务；默认关闭。返回是否启动。"""
    main = _main()
    global _TRACKING_SCHEDULER_TASK, _TRACKING_SCHEDULER_STOP
    if _TRACKING_SCHEDULER_TASK is not None and not _TRACKING_SCHEDULER_TASK.done():
        return False
    if not main.tracking_scheduler_service.tracking_enabled_from_env():
        return False
    try:
        daily_at = main.tracking_scheduler_service.daily_at_from_env()
    except main.tracking_scheduler_service.TrackingConfigError as exc:
        main.logger.warning("tracking.scheduler disabled invalid_config=%s", exc)
        return False
    offset_minutes = main.tracking_timezone_offset_minutes()
    active_runner = runner if runner is not None else main._build_tracking_runner()
    try:
        interval = float(interval_seconds)
    except (TypeError, ValueError):
        interval = 30.0
    if interval <= 0:
        interval = 30.0
    stop_event = asyncio.Event()
    _TRACKING_SCHEDULER_STOP = stop_event
    _TRACKING_SCHEDULER_TASK = asyncio.create_task(
        main._tracking_scheduler_loop(
            stop_event, active_runner, daily_at=daily_at,
            offset_minutes=offset_minutes, interval_seconds=interval,
        )
    )
    main.logger.info(
        "tracking.scheduler started daily_at=%s offset_minutes=%d interval_seconds=%s",
        daily_at, offset_minutes, interval,
    )
    return True


async def stop_tracking_scheduler() -> None:
    main = _main()
    global _TRACKING_SCHEDULER_TASK, _TRACKING_SCHEDULER_STOP
    task = _TRACKING_SCHEDULER_TASK
    stop_event = _TRACKING_SCHEDULER_STOP
    _TRACKING_SCHEDULER_TASK = None
    _TRACKING_SCHEDULER_STOP = None
    if stop_event is not None:
        stop_event.set()
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(task, timeout=5.0)
    except asyncio.TimeoutError:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001
        main.logger.warning("tracking.scheduler stop error=%s", type(exc).__name__)
