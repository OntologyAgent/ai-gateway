"""采集与分析编排（M15.3–M15.5 / M15.10 / WP5A）：单飞锁、模板同步、抓取、基线、变化分析与告警。"""

from __future__ import annotations

import logging
import threading
import uuid
from typing import Any, Callable
from urllib.parse import urlparse

from server.system.gateway_presets import load_gateway_presets
from server.tracking import analyzer as analyzer_service
from server.tracking import common
from server.tracking import diff as diff_service
from server.tracking import fetcher as fetcher_service
from server.tracking import sources as sources_service
from server.tracking import store

logger = logging.getLogger("agw.tracking")

_RUN_LOCK = threading.Lock()


def _resolve_preset(provider: dict[str, Any], presets_by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    provider_id = str(provider.get("provider_id") or "")
    provider_type = provider.get("type")
    if isinstance(provider_type, str) and provider_type.strip() and provider_type.strip() != "custom":
        candidate = presets_by_id.get(provider_type.strip())
        if candidate is not None:
            return candidate
    return presets_by_id.get(provider_id)


class TrackingRunner:
    """一次运行的编排器；单进程内单飞，依赖可注入便于测试。"""

    def __init__(
        self,
        admin_db: str | None,
        registry_db: str | None,
        *,
        presets: list[dict[str, Any]] | None = None,
        preset_loader: Callable[[], list[dict[str, Any]]] | None = None,
        fetch: Callable[..., dict[str, Any]] = fetcher_service.fetch_url,
        extract: Callable[..., dict[str, Any]] = fetcher_service.extract_text,
        model_call: Callable[[list[dict[str, str]]], str] | None = None,
        analyze: Callable[..., dict[str, Any]] = analyzer_service.analyze_change,
        allow_loopback: bool = False,
        timeout: float = fetcher_service.DEFAULT_TIMEOUT_SECONDS,
        max_bytes: int = fetcher_service.DEFAULT_MAX_BYTES,
        max_redirects: int = fetcher_service.DEFAULT_MAX_REDIRECTS,
        host_limiter: fetcher_service.HostRateLimiter | None = None,
        now_fn: Callable[[], str] | None = None,
        notifier: Callable[[str, dict[str, Any]], None] | None = None,
        config_summary_provider: Callable[[str], dict[str, Any] | None] | None = None,
        on_run_finished: Callable[[dict[str, Any]], None] | None = None,
        prune_snapshots: bool = True,
        keep_days: int = 180,
    ) -> None:
        self.admin_db = admin_db
        self.registry_db = registry_db
        self.presets = presets
        self.preset_loader = preset_loader
        self.fetch = fetch
        self.extract = extract
        self.model_call = model_call
        self.analyze = analyze
        self.allow_loopback = allow_loopback
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.host_limiter = host_limiter or fetcher_service.HostRateLimiter()
        self.now_fn = now_fn or (lambda: common.utc_now_iso())
        self.notifier = notifier
        self.config_summary_provider = config_summary_provider
        self.on_run_finished = on_run_finished
        self.prune_snapshots_enabled = prune_snapshots
        self.keep_days = keep_days

    def _now(self) -> str:
        value = self.now_fn()
        return str(value)

    def _load_presets(self) -> tuple[list[dict[str, Any]] | None, str | None]:
        if self.presets is not None:
            return (list(self.presets), None) if isinstance(self.presets, list) else (None, "presets_invalid")
        try:
            loaded = self.preset_loader() if self.preset_loader is not None else load_gateway_presets()
        except Exception as exc:  # noqa: BLE001
            detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            return None, "template_unavailable:" + detail[:120]
        if not isinstance(loaded, list):
            return None, "template_unavailable:invalid_shape"
        return [item for item in loaded if isinstance(item, dict)], None

    def _notify(self, event: str, detail: dict[str, Any], *, now_iso: str) -> None:
        try:
            store.record_event(self.admin_db, event, detail=detail, now_iso=now_iso)
        except Exception as exc:  # noqa: BLE001
            logger.warning("tracking event write failed event=%s error=%s", event, type(exc).__name__)
        if self.notifier is None:
            return
        try:
            self.notifier(event, detail)
        except Exception as exc:  # noqa: BLE001
            logger.warning("tracking notifier failed event=%s error=%s", event, type(exc).__name__)

    def _fail_run(
        self,
        run_id: str,
        *,
        trigger: str,
        triggered_by: str | None,
        now_iso: str,
        message: str,
    ) -> dict[str, Any]:
        try:
            store.create_run(
                self.admin_db, run_id, trigger=trigger, triggered_by=triggered_by,
                now_iso=now_iso, provider_count=0, source_count=0,
            )
            store.finish_run(
                self.admin_db, run_id, status="failed", changed_count=0, failed_count=0,
                analysis_mode=None, error_summary=message, now_iso=now_iso,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("tracking run record failed error=%s", type(exc).__name__)
        return {
            "ok": False,
            "run_id": run_id,
            "status": "failed",
            "trigger": trigger,
            "provider_count": 0,
            "source_count": 0,
            "changed_count": 0,
            "failed_count": 0,
            "analysis_mode": None,
            "proposals_created": 0,
            "proposals_merged": 0,
            "error_summary": message,
        }

    def _record_failure(
        self,
        *,
        run_id: str,
        provider_id: str,
        source: dict[str, Any],
        code: str,
        detail: str,
        http_status: int | None,
        now_iso: str,
        parse_failure: bool,
    ) -> dict[str, Any]:
        source_id = str(source.get("source_id") or "")
        message = f"{code}: {detail}"[:500]
        store.add_run_item(
            self.admin_db, run_id, provider_id, source_id, status="failed",
            http_status=http_status, error=message,
        )
        store.update_source_failure(
            self.admin_db, provider_id, source_id, checked_at=now_iso,
            error=message, http_status=http_status, now_iso=now_iso,
        )
        streak = store.source_failure_streak(self.admin_db, provider_id, source_id)
        base = {
            "provider_id": provider_id,
            "source_id": source_id,
            "code": code,
            "http_status": http_status,
            "failure_streak": streak,
        }
        if parse_failure:
            self._notify("source_parse_failed", base, now_iso=now_iso)
        elif streak == 3:
            self._notify("source_failure_alert", base, now_iso=now_iso)
        return {"status": "failed", "error": message, "http_status": http_status, "code": code}

    def _process_source(
        self,
        *,
        run_id: str,
        provider_id: str,
        source: dict[str, Any],
        now_iso: str,
    ) -> dict[str, Any]:
        source_id = str(source.get("source_id") or "")
        url = str(source.get("url") or "")
        previous = store.latest_snapshot(self.admin_db, provider_id, source_id)
        last_hash = str(source.get("last_content_hash") or "")
        host = (urlparse(url).hostname or "").lower()
        try:
            self.host_limiter.wait(host)
            fetched = self.fetch(
                url,
                allow_loopback=self.allow_loopback,
                timeout=self.timeout,
                max_bytes=self.max_bytes,
                max_redirects=self.max_redirects,
            )
        except fetcher_service.FetchError as exc:
            return self._record_failure(
                run_id=run_id, provider_id=provider_id, source=source, code=exc.code,
                detail=exc.detail, http_status=exc.status, now_iso=now_iso, parse_failure=False,
            )
        except Exception as exc:  # noqa: BLE001
            return self._record_failure(
                run_id=run_id, provider_id=provider_id, source=source, code="fetch_failed",
                detail=type(exc).__name__, http_status=None, now_iso=now_iso, parse_failure=False,
            )
        try:
            extracted = self.extract(fetched.get("raw_bytes") or b"", fetched.get("content_type") or "", fetched.get("url") or url)
        except fetcher_service.FetchError as exc:
            parse_failure = exc.code in ("parse_error", "empty_content", "unsupported_content")
            return self._record_failure(
                run_id=run_id, provider_id=provider_id, source=source, code=exc.code,
                detail=exc.detail, http_status=fetched.get("status"), now_iso=now_iso,
                parse_failure=parse_failure,
            )
        except ValueError as exc:
            return self._record_failure(
                run_id=run_id, provider_id=provider_id, source=source, code="parse_error",
                detail=str(exc)[:200], http_status=fetched.get("status"), now_iso=now_iso,
                parse_failure=True,
            )
        except Exception as exc:  # noqa: BLE001
            return self._record_failure(
                run_id=run_id, provider_id=provider_id, source=source, code="parse_error",
                detail=type(exc).__name__, http_status=fetched.get("status"), now_iso=now_iso,
                parse_failure=True,
            )
        text = str(extracted.get("text") or "")
        title = str(extracted.get("title") or "")
        content_hash = common.sha256_hex(text)
        raw_hash = fetched.get("raw_hash") or common.sha256_hex(fetched.get("raw_bytes") or b"")
        final_url = str(fetched.get("url") or url)
        http_status = fetched.get("status")
        raw_bytes = fetched.get("raw_bytes") or b""
        baseline = not last_hash and previous is None
        if baseline:
            snapshot_id = store.save_snapshot(
                self.admin_db, provider_id=provider_id, source_id=source_id, url=final_url,
                fetched_at=now_iso, content_hash=content_hash, raw_hash=raw_hash,
                http_status=http_status, content_type=fetched.get("content_type") or "",
                title=title, text_content=text, raw_body=raw_bytes, now_iso=now_iso,
            )
            store.update_source_success(
                self.admin_db, provider_id, source_id, checked_at=now_iso,
                http_status=http_status, content_hash=content_hash, snapshot_id=snapshot_id,
                now_iso=now_iso,
            )
            store.add_run_item(
                self.admin_db, run_id, provider_id, source_id, status="baseline",
                http_status=http_status, snapshot_id=snapshot_id,
            )
            return {"status": "baseline", "snapshot_id": snapshot_id}
        if content_hash == last_hash:
            store.update_source_success(
                self.admin_db, provider_id, source_id, checked_at=now_iso,
                http_status=http_status, now_iso=now_iso,
            )
            store.add_run_item(
                self.admin_db, run_id, provider_id, source_id, status="unchanged",
                http_status=http_status, snapshot_id=source.get("last_snapshot_id"),
            )
            return {"status": "unchanged"}
        snapshot_id = store.save_snapshot(
            self.admin_db, provider_id=provider_id, source_id=source_id, url=final_url,
            fetched_at=now_iso, content_hash=content_hash, raw_hash=raw_hash,
            http_status=http_status, content_type=fetched.get("content_type") or "",
            title=title, text_content=text, raw_body=raw_bytes, now_iso=now_iso,
        )
        store.update_source_success(
            self.admin_db, provider_id, source_id, checked_at=now_iso, http_status=http_status,
            changed_at=now_iso, content_hash=content_hash, snapshot_id=snapshot_id, now_iso=now_iso,
        )
        store.add_run_item(
            self.admin_db, run_id, provider_id, source_id, status="changed",
            http_status=http_status, snapshot_id=snapshot_id,
        )
        old_text = str(previous.get("text_content") or "") if previous else ""
        fragments = diff_service.extract_change_fragments(old_text, text)
        allowed_urls = [url, final_url]
        if previous and previous.get("url"):
            allowed_urls.append(str(previous["url"]))
        config_summary = None
        if self.config_summary_provider is not None:
            try:
                config_summary = self.config_summary_provider(provider_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("tracking config summary failed provider=%s error=%s", provider_id, type(exc).__name__)
        analysis = self.analyze(
            provider_id, source, old_text, text, fragments=fragments,
            allowed_urls=allowed_urls, config_summary=config_summary,
            call_model=self.model_call,
        )
        analysis_mode = str(analysis.get("analysis_mode") or "rule")
        if analysis_mode == "rule":
            # 分析不可用（模型未配置/失败/输出非法）回落规则：写事件供 tracking_failure 规则连续计数。
            self._notify(
                "analysis_unavailable",
                {
                    "provider_id": provider_id,
                    "source_id": source_id,
                    "run_id": run_id,
                    "analysis_mode": analysis_mode,
                    "fallback_reason": str(analysis.get("fallback_reason") or "")[:120],
                },
                now_iso=now_iso,
            )
        else:
            self._notify(
                "analysis_llm",
                {
                    "provider_id": provider_id,
                    "source_id": source_id,
                    "run_id": run_id,
                    "analysis_mode": analysis_mode,
                },
                now_iso=now_iso,
            )
        created = 0
        merged = 0
        for finding in analysis.get("findings") or []:
            saved = store.persist_finding(
                self.admin_db, provider_id=provider_id, finding=finding, source=source,
                snapshot_id=snapshot_id, observed_at=now_iso, now_iso=now_iso,
                analysis_mode=str(analysis.get("analysis_mode") or "rule"),
                analysis_model=analysis.get("analysis_model"),
                prompt_version=analysis.get("prompt_version"),
            )
            if saved.get("merged"):
                merged += 1
            else:
                created += 1
        return {
            "status": "changed",
            "snapshot_id": snapshot_id,
            "analysis_mode": analysis.get("analysis_mode"),
            "proposals_created": created,
            "proposals_merged": merged,
        }

    def _run_finished(self, result: dict[str, Any]) -> dict[str, Any]:
        if self.on_run_finished is not None:
            try:
                self.on_run_finished(result)
            except Exception as exc:  # noqa: BLE001
                logger.warning("tracking post-run hook failed error=%s", type(exc).__name__)
        return result

    def run_once(
        self,
        *,
        trigger: str = "manual",
        triggered_by: str | None = None,
        provider_id: str | None = None,
        source_id: str | None = None,
    ) -> dict[str, Any]:
        """运行一次跟踪。可按 provider_id / source_id 限定范围（单源重试），仍受单飞锁保护。"""
        if not _RUN_LOCK.acquire(blocking=False):
            return {"ok": False, "status": "busy", "error": "run_in_progress", "trigger": trigger}
        try:
            now_iso = self._now()
            run_id = "tr_" + uuid.uuid4().hex[:16]
            try:
                registry_rows = store.read_registry_providers(self.registry_db)
                explicit_flags = store.read_tracking_providers(self.admin_db)
            except Exception as exc:  # noqa: BLE001
                message = str(exc) if isinstance(exc, store.TrackingNotReady) else type(exc).__name__
                return self._fail_run(
                    run_id, trigger=trigger, triggered_by=triggered_by, now_iso=now_iso,
                    message=message[:300],
                )
            active = sources_service.select_active_providers(registry_rows, explicit_flags)
            if provider_id:
                active = [item for item in active if str(item.get("provider_id")) == provider_id]
            if not active:
                store.create_run(
                    self.admin_db, run_id, trigger=trigger, triggered_by=triggered_by,
                    now_iso=now_iso, provider_count=0, source_count=0,
                )
                store.finish_run(
                    self.admin_db, run_id, status="completed", changed_count=0, failed_count=0,
                    analysis_mode=None, error_summary=None, now_iso=now_iso,
                )
                return self._run_finished({
                    "ok": True, "run_id": run_id, "status": "completed", "trigger": trigger,
                    "provider_count": 0, "source_count": 0, "changed_count": 0, "failed_count": 0,
                    "baseline_count": 0, "unchanged_count": 0, "analysis_mode": None,
                    "proposals_created": 0, "proposals_merged": 0, "error_summary": None,
                })
            presets, presets_error = self._load_presets()
            template_errors: list[str] = []
            if presets is not None:
                presets_by_id = {
                    str(item.get("preset_id")): item for item in presets if isinstance(item, dict) and item.get("preset_id")
                }
                for provider in active:
                    provider_id = str(provider["provider_id"])
                    preset = _resolve_preset(provider, presets_by_id)
                    if preset is None:
                        continue
                    try:
                        template_sources = sources_service.parse_template_sources(
                            preset, allow_loopback=self.allow_loopback
                        )
                        store.sync_template_sources(
                            self.admin_db, provider_id, template_sources, now_iso=now_iso,
                            allow_loopback=self.allow_loopback,
                        )
                    except (sources_service.SourceValidationError, store.TrackingValidationError) as exc:
                        template_errors.append(f"{provider_id}: {exc}"[:300])
            sources_by_provider: dict[str, list[dict[str, Any]]] = {}
            for provider in active:
                pid = str(provider["provider_id"])
                items = store.load_tracking_sources(
                    self.admin_db, provider_id=pid, enabled_only=True
                )
                if source_id is not None:
                    items = [item for item in items if str(item.get("source_id")) == source_id]
                sources_by_provider[pid] = items
            total_sources = sum(len(items) for items in sources_by_provider.values())
            if presets is None and total_sources == 0:
                return self._fail_run(
                    run_id, trigger=trigger, triggered_by=triggered_by, now_iso=now_iso,
                    message=(presets_error or "template_unavailable") + "；且没有已同步数据源",
                )
            store.create_run(
                self.admin_db, run_id, trigger=trigger, triggered_by=triggered_by, now_iso=now_iso,
                provider_count=len(active), source_count=total_sources,
            )
            changed_count = 0
            failed_count = 0
            baseline_count = 0
            unchanged_count = 0
            proposals_created = 0
            proposals_merged = 0
            modes: set[str] = set()
            errors: list[str] = list(template_errors)
            try:
                for provider in active:
                    provider_id = str(provider["provider_id"])
                    for source in sources_by_provider.get(provider_id, []):
                        result = self._process_source(
                            run_id=run_id, provider_id=provider_id, source=source, now_iso=now_iso
                        )
                        status = result.get("status")
                        if status == "failed":
                            failed_count += 1
                            errors.append(f"{provider_id}/{source.get('source_id')}: {result.get('error')}")
                        elif status == "changed":
                            changed_count += 1
                            proposals_created += int(result.get("proposals_created") or 0)
                            proposals_merged += int(result.get("proposals_merged") or 0)
                            if result.get("analysis_mode"):
                                modes.add(str(result["analysis_mode"]))
                        elif status == "baseline":
                            baseline_count += 1
                        elif status == "unchanged":
                            unchanged_count += 1
                analysis_mode = next(iter(modes)) if len(modes) == 1 else ("mixed" if modes else None)
                error_summary = "; ".join(errors[:5])[:1000] if errors else None
                store.finish_run(
                    self.admin_db, run_id, status="completed", changed_count=changed_count,
                    failed_count=failed_count, analysis_mode=analysis_mode,
                    error_summary=error_summary, now_iso=self._now(),
                )
            except Exception as exc:  # noqa: BLE001
                message = "run_failed:" + type(exc).__name__
                try:
                    store.finish_run(
                        self.admin_db, run_id, status="failed", changed_count=changed_count,
                        failed_count=failed_count, analysis_mode=None, error_summary=message,
                        now_iso=self._now(),
                    )
                except Exception:  # noqa: BLE001
                    pass
                return {
                    "ok": False, "run_id": run_id, "status": "failed", "trigger": trigger,
                    "provider_count": len(active), "source_count": total_sources,
                    "changed_count": changed_count, "failed_count": failed_count,
                    "analysis_mode": None, "proposals_created": proposals_created,
                    "proposals_merged": proposals_merged, "error_summary": message,
                }
            if self.prune_snapshots_enabled:
                try:
                    store.prune_snapshots(self.admin_db, now_iso=self._now(), keep_days=self.keep_days)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("tracking snapshot prune failed error=%s", type(exc).__name__)
            return self._run_finished({
                "ok": True,
                "run_id": run_id,
                "status": "completed",
                "trigger": trigger,
                "provider_count": len(active),
                "source_count": total_sources,
                "changed_count": changed_count,
                "failed_count": failed_count,
                "baseline_count": baseline_count,
                "unchanged_count": unchanged_count,
                "analysis_mode": analysis_mode,
                "proposals_created": proposals_created,
                "proposals_merged": proposals_merged,
                "error_summary": error_summary,
            })
        finally:
            _RUN_LOCK.release()
