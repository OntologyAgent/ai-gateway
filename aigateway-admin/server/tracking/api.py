"""上游动态跟踪管理接口（M15 / V1.2 WP5A）：路由层。

- 读接口需要 config.read，写接口需要 config.write（由 main 的默认拒绝中间件按路由分类执行）。
- 不返回原文快照全文；提案只返回结构化字段与有限证据片段。
- 管理库缺跟踪表或登记库不可读返回 503 tracking_not_ready；参数错误统一 422。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.pricing import service as pricing_service
from server.system import write_confirm as confirm_layer
from server.tracking import analyzer as analyzer_service
from server.tracking import common
from server.tracking import sources as sources_service
from server.tracking import store
from server.tracking import workflow

router = APIRouter()

_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_PROPOSAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PROPOSAL_STATUSES = ("pending", "applying", "applied", "rejected", "ignored", "stale")
PROVIDER_UPDATE_FIELDS = frozenset({"enabled"})
SOURCE_UPDATE_FIELDS = frozenset({"enabled", "url", "label", "extract_hint", "kind"})
CUSTOM_SOURCE_FIELDS = frozenset({"source_id", "kind", "url", "label", "extract_hint", "enabled_by_default"})
PROPOSAL_EDIT_FIELDS = frozenset({"title", "summary", "proposed_fields", "requires_review", "effective_from", "effective_to"})
PROPOSAL_DECISION_FIELDS = frozenset({"reason"})
RUN_FILTER_FIELDS = frozenset({"provider_id", "source_id"})


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str, *, field: str | None = None):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.field = field


def _main():
    from server import main as admin_main

    return admin_main


def _now_iso() -> str:
    return common.utc_now_iso()


def _json_error(exc: ApiError) -> JSONResponse:
    body: dict[str, Any] = {"error": exc.code, "detail": exc.detail}
    if exc.field:
        body["field"] = exc.field
    return JSONResponse(body, status_code=exc.status)


def _exc_response(exc: Exception, *, not_found_code: str | None = None) -> JSONResponse:
    if isinstance(exc, store.TrackingNotReady):
        return JSONResponse({"error": "tracking_not_ready", "detail": str(exc)}, status_code=503)
    if isinstance(exc, store.TrackingNotFound):
        return JSONResponse(
            {"error": not_found_code or "tracking_not_found", "detail": str(exc)}, status_code=404
        )
    if isinstance(exc, store.TrackingConflict):
        body: dict[str, Any] = {"error": exc.code, "detail": str(exc)}
        if exc.status:
            body["status"] = exc.status
        return JSONResponse(body, status_code=409)
    if isinstance(exc, (store.TrackingValidationError, sources_service.SourceValidationError)):
        return JSONResponse(
            {"error": "invalid_tracking_request", "detail": str(exc)}, status_code=422
        )
    return JSONResponse(
        {"error": "tracking_not_ready", "detail": "跟踪数据读写失败：" + type(exc).__name__},
        status_code=503,
    )


def _source_public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider_id": row.get("provider_id"),
        "source_id": row.get("source_id"),
        "kind": row.get("kind"),
        "url": row.get("url"),
        "label": row.get("label") or "",
        "extract_hint": row.get("extract_hint") or "",
        "enabled": bool(row.get("enabled")),
        "origin": row.get("origin") or "template",
        "template_overridden": bool(row.get("template_overridden")),
        "last_checked_at": row.get("last_checked_at"),
        "last_changed_at": row.get("last_changed_at"),
        "last_http_status": row.get("last_http_status"),
        "last_error": row.get("last_error"),
        "last_snapshot_id": row.get("last_snapshot_id"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _proposal_public(row: dict[str, Any]) -> dict[str, Any]:
    payload = row.get("payload_json")
    if not isinstance(payload, dict):
        payload = {}
    return {
        "id": row.get("id"),
        "provider_id": row.get("provider_id"),
        "change_type": row.get("change_type"),
        "change_level": row.get("change_level"),
        "logical_key": row.get("logical_key"),
        "title": row.get("title"),
        "status": row.get("status"),
        "target_op": row.get("target_op"),
        "payload": payload,
        "effective_from": row.get("effective_from"),
        "effective_to": row.get("effective_to"),
        "confidence": row.get("confidence"),
        "analysis_mode": row.get("analysis_mode"),
        "analysis_model": row.get("analysis_model"),
        "prompt_version": row.get("prompt_version"),
        "merge_count": row.get("merge_count"),
        "first_seen_at": row.get("first_seen_at"),
        "last_seen_at": row.get("last_seen_at"),
        "applied_change_id": row.get("applied_change_id"),
        "decided_by": row.get("decided_by"),
        "decided_at": row.get("decided_at"),
        "decision_reason": row.get("decision_reason"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _run_summary(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        key: row.get(key)
        for key in (
            "run_id", "started_at", "finished_at", "trigger", "status", "provider_count",
            "source_count", "changed_count", "failed_count", "analysis_mode", "error_summary",
            "triggered_by",
        )
    }


def overview_data(
    admin_db: str | None,
    registry_db: str | None,
    *,
    now_iso: str | None = None,
    latest_limit: int = 5,
) -> dict[str, Any]:
    now = now_iso or _now_iso()
    counts = store.pending_proposal_counts(admin_db)
    latest = store.list_proposals(admin_db, status="pending", limit=latest_limit)
    evidence = store.latest_evidence_by_proposal(admin_db, [str(row.get("id") or "") for row in latest])
    runs = store.list_runs(admin_db, limit=1)
    items = []
    for row in latest:
        found = evidence.get(str(row.get("id") or ""), {})
        items.append(
            {
                "id": row.get("id"),
                "provider_id": row.get("provider_id"),
                "change_type": row.get("change_type"),
                "change_level": row.get("change_level"),
                "title": row.get("title"),
                "target_op": row.get("target_op"),
                "effective_from": row.get("effective_from"),
                "source_id": found.get("source_id"),
                "source_url": found.get("url"),
                "confidence": row.get("confidence"),
                "merge_count": row.get("merge_count"),
                "updated_at": row.get("updated_at"),
            }
        )
    return {
        "sampled_at": now,
        "pending": {"total": sum(counts.values()), "by_type": counts},
        "latest_proposals": items,
        "last_run": _run_summary(runs[0] if runs else None),
    }


def providers_data(admin_db: str | None, registry_db: str | None, *, now_iso: str | None = None) -> dict[str, Any]:
    now = now_iso or _now_iso()
    registry_rows = store.read_registry_providers(registry_db)
    explicit = store.read_tracking_providers(admin_db)
    source_rows = store.load_tracking_sources(admin_db)
    by_provider: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in source_rows:
        by_provider[str(row.get("provider_id") or "")].append(row)
    providers: list[dict[str, Any]] = []
    for provider in registry_rows:
        provider_id = str(provider["provider_id"])
        flag = explicit.get(provider_id)
        explicit_enabled = flag.get("enabled") if flag else None
        items = by_provider.get(provider_id, [])
        providers.append(
            {
                "provider_id": provider_id,
                "name": provider.get("name") or provider_id,
                "enabled": bool(provider.get("enabled")),
                "type": provider.get("type"),
                "enabled_endpoints": int(provider.get("enabled_endpoints") or 0),
                "explicit_enabled": explicit_enabled,
                "tracking_enabled": sources_service.provider_tracking_scope(
                    provider, int(provider.get("enabled_endpoints") or 0), explicit_enabled
                ),
                "scope_status": sources_service.scope_status_label(
                    provider, int(provider.get("enabled_endpoints") or 0), explicit_enabled
                ),
                "enabled_source_count": sum(1 for item in items if item.get("enabled")),
                "sources": [_source_public(item) for item in items],
            }
        )
    return {"sampled_at": now, "providers": providers}


def runs_data(admin_db: str | None, *, limit: int, now_iso: str | None = None) -> dict[str, Any]:
    now = now_iso or _now_iso()
    runs: list[dict[str, Any]] = []
    for row in store.list_runs(admin_db, limit=limit):
        detail = store.get_run(admin_db, str(row["run_id"])) or row
        runs.append(detail)
    return {"sampled_at": now, "runs": runs}


def proposal_list_data(
    admin_db: str | None,
    *,
    status: str | None = None,
    change_type: str | None = None,
    provider_id: str | None = None,
    limit: int = 50,
    now_iso: str | None = None,
) -> dict[str, Any]:
    rows = store.list_proposals(
        admin_db, status=status, provider_id=provider_id, change_type=change_type, limit=limit
    )
    return {
        "sampled_at": now_iso or _now_iso(),
        "proposals": [_proposal_public(row) for row in rows],
        "total": len(rows),
    }


def proposal_detail_data(
    admin_db: str | None, proposal_id: str, *, now_iso: str | None = None
) -> dict[str, Any] | None:
    detail = store.get_proposal(admin_db, proposal_id)
    if detail is None:
        return None
    return {
        "sampled_at": now_iso or _now_iso(),
        "proposal": _proposal_public(detail["proposal"]),
        "evidence": detail["evidence"],
        "revisions": detail["revisions"],
        "events": detail["events"],
    }


async def _body_object(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise ApiError(422, "invalid_tracking_request", "请求体必须是合法 JSON 对象") from exc
    if not isinstance(body, dict):
        raise ApiError(422, "invalid_tracking_request", "请求体必须是 JSON 对象")
    return body


def _check_fields(body: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(body.keys()) - allowed)
    if unknown:
        raise ApiError(422, "invalid_tracking_request", "包含不认识的字段：" + "、".join(str(key) for key in unknown))


def _validate_limit(value: int, *, default: int, high: int = 200) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(422, "invalid_tracking_query", "limit 必须是整数", field="limit") from exc
    if limit < 1 or limit > high:
        raise ApiError(422, "invalid_tracking_query", f"limit 必须在 1 到 {high} 之间", field="limit")
    return limit


def _require_provider(admin_main, provider_id: str) -> None:
    if not isinstance(provider_id, str) or not _ID_RE.match(provider_id):
        raise ApiError(422, "invalid_tracking_request", "接入方编号非法", field="provider_id")
    rows = store.read_registry_providers(admin_main.REGISTRY_DB)
    if not any(row.get("provider_id") == provider_id for row in rows):
        raise ApiError(404, "tracking_provider_not_found", f"找不到接入方：{provider_id}")


def _run_filter(admin_main, provider_id: Any, source_id: Any) -> tuple[str | None, str | None]:
    """校验运行/重试过滤参数：只接受已知接入方与已启用数据源。"""
    if provider_id is not None:
        if not isinstance(provider_id, str) or not _ID_RE.match(provider_id):
            raise ApiError(422, "invalid_tracking_request", "接入方编号非法", field="provider_id")
    if source_id is not None:
        if not isinstance(source_id, str) or not _ID_RE.match(source_id):
            raise ApiError(422, "invalid_tracking_request", "数据源编号非法", field="source_id")
    if source_id is not None and provider_id is None:
        raise ApiError(422, "invalid_tracking_request", "指定 source_id 时必须同时提供 provider_id", field="provider_id")
    if provider_id is None:
        return None, None
    _require_provider(admin_main, provider_id)
    if source_id is not None:
        rows = store.load_tracking_sources(admin_main.ADMIN_DB, provider_id=provider_id)
        found = next((row for row in rows if str(row.get("source_id") or "") == source_id), None)
        if found is None:
            raise ApiError(404, "tracking_source_not_found", f"找不到数据源：{provider_id}/{source_id}")
        if not found.get("enabled"):
            raise ApiError(422, "invalid_tracking_request", "数据源未启用，不能运行", field="source_id")
    return provider_id, source_id


def _run_error_response(result: dict[str, Any]) -> JSONResponse | None:
    if result.get("ok"):
        return None
    if result.get("status") == "busy":
        return JSONResponse(
            {"error": "tracking_run_in_progress", "detail": "已有一个跟踪运行在进行中。", "result": result},
            status_code=409,
        )
    return JSONResponse(
        {
            "error": "tracking_run_failed",
            "detail": result.get("error_summary") or "跟踪运行失败",
            "result": result,
        },
        status_code=502,
    )


def _bad_control(text: str, *, allow_newlines: bool = False) -> bool:
    allowed = {"\n", "\t"} if allow_newlines else set()
    return any((ord(ch) < 32 or ord(ch) == 127) and ch not in allowed for ch in text)


def _validate_proposal_edit(body: dict[str, Any]) -> dict[str, Any]:
    if not body:
        raise ApiError(422, "invalid_tracking_request", "至少提供 title / summary / proposed_fields / requires_review / effective_from / effective_to 之一")
    _check_fields(body, PROPOSAL_EDIT_FIELDS)
    updates: dict[str, Any] = {}
    if "title" in body:
        value = body["title"]
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.strip()) > analyzer_service.MAX_TITLE_CHARS
            or _bad_control(value)
        ):
            raise ApiError(422, "invalid_tracking_request", "title 必须是非空文本（最长 200 字、无控制字符）", field="title")
        updates["title"] = value.strip()
    if "summary" in body:
        value = body["summary"]
        if (
            not isinstance(value, str)
            or len(value) > analyzer_service.MAX_SUMMARY_CHARS
            or _bad_control(value, allow_newlines=True)
        ):
            raise ApiError(422, "invalid_tracking_request", "summary 必须是字符串（最长 1000 字）", field="summary")
        updates["summary"] = value.strip()
    if "proposed_fields" in body:
        value = body["proposed_fields"]
        if not isinstance(value, dict):
            raise ApiError(422, "invalid_tracking_request", "proposed_fields 必须是 JSON 对象", field="proposed_fields")
        ok, reason = common.bounded_json_bytes(value, analyzer_service.MAX_FIELDS_JSON_BYTES)
        if not ok:
            raise ApiError(422, "invalid_tracking_request", "proposed_fields " + str(reason), field="proposed_fields")
        updates["proposed_fields"] = value
    if "requires_review" in body:
        value = body["requires_review"]
        if not isinstance(value, bool):
            raise ApiError(422, "invalid_tracking_request", "requires_review 必须是布尔值", field="requires_review")
        updates["requires_review"] = value
    for field in ("effective_from", "effective_to"):
        if field in body:
            value = body[field]
            if value is None or value == "":
                updates[field] = None
            elif not isinstance(value, str):
                raise ApiError(422, "invalid_tracking_request", f"{field} 必须是字符串或 null", field=field)
            else:
                normalized = pricing_service.normalize_price_time(value)
                if normalized is None:
                    raise ApiError(422, "invalid_tracking_request", f"{field} 不是带时区的秒级 RFC 3339", field=field)
                updates[field] = normalized
    if updates.get("effective_to") and updates.get("effective_from"):
        if updates["effective_to"] <= updates["effective_from"]:
            raise ApiError(422, "invalid_tracking_request", "effective_to 必须晚于 effective_from", field="effective_to")
    return updates


def _validate_decision_body(body: dict[str, Any]) -> str:
    _check_fields(body, PROPOSAL_DECISION_FIELDS)
    reason = body.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ApiError(422, "invalid_tracking_request", "忽略或驳回需要填写理由", field="reason")
    text = reason.strip()
    if len(text) > 500:
        raise ApiError(422, "invalid_tracking_request", "理由最长 500 字", field="reason")
    return text


def _require_proposal_action(admin_main, ctx: dict[str, Any], proposal: dict[str, Any]):
    action = workflow.proposal_action(proposal)
    role = admin_main._role_of(ctx.get("account_id"))
    decision = admin_main.evaluate(role, action)
    if not decision.allowed:
        return admin_main._forbidden(action, reason=decision.reason)
    return None


def _detail_payload(detail: dict[str, Any], *, ok: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sampled_at": _now_iso(),
        "proposal": _proposal_public(detail["proposal"]),
        "evidence": detail["evidence"],
        "revisions": detail["revisions"],
        "events": detail["events"],
    }
    if ok:
        payload["ok"] = True
    return payload


@router.get("/api/tracking/overview")
async def tracking_overview(request: Request) -> JSONResponse:
    admin_main = _main()
    if admin_main._session(request) is None:
        return admin_main._unauthorized()
    try:
        return JSONResponse(overview_data(admin_main.ADMIN_DB, admin_main.REGISTRY_DB))
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)


@router.get("/api/tracking/providers")
async def tracking_providers(request: Request) -> JSONResponse:
    admin_main = _main()
    if admin_main._session(request) is None:
        return admin_main._unauthorized()
    try:
        return JSONResponse(providers_data(admin_main.ADMIN_DB, admin_main.REGISTRY_DB))
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)


@router.put("/api/tracking/providers/{provider_id}")
async def tracking_set_provider(request: Request, provider_id: str) -> JSONResponse:
    admin_main = _main()
    ctx = admin_main._session(request)
    if ctx is None:
        return admin_main._unauthorized()
    try:
        body = await _body_object(request)
        _check_fields(body, PROVIDER_UPDATE_FIELDS)
        if "enabled" not in body:
            raise ApiError(422, "invalid_tracking_request", "缺少字段：enabled", field="enabled")
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise ApiError(422, "invalid_tracking_request", "enabled 必须是布尔值", field="enabled")
        _require_provider(admin_main, provider_id)
        store.set_provider_tracking(
            admin_main.ADMIN_DB, provider_id, enabled,
            actor=admin_main._actor_id(ctx), now_iso=_now_iso(),
        )
        data = providers_data(admin_main.ADMIN_DB, admin_main.REGISTRY_DB)
        provider = next((item for item in data["providers"] if item["provider_id"] == provider_id), None)
        return JSONResponse({"ok": True, "provider": provider, "sampled_at": data["sampled_at"]})
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)


@router.put("/api/tracking/providers/{provider_id}/sources/{source_id}")
async def tracking_update_source(request: Request, provider_id: str, source_id: str) -> JSONResponse:
    admin_main = _main()
    if admin_main._session(request) is None:
        return admin_main._unauthorized()
    try:
        if not _ID_RE.match(provider_id):
            raise ApiError(422, "invalid_tracking_request", "接入方编号非法", field="provider_id")
        if not _ID_RE.match(source_id):
            raise ApiError(422, "invalid_tracking_request", "数据源编号非法", field="source_id")
        body = await _body_object(request)
        _check_fields(body, SOURCE_UPDATE_FIELDS)
        if not body:
            raise ApiError(422, "invalid_tracking_request", "至少提供 enabled / url / label / extract_hint / kind 之一")
        if "enabled" in body and not isinstance(body["enabled"], bool):
            raise ApiError(422, "invalid_tracking_request", "enabled 必须是布尔值", field="enabled")
        for key in ("url", "label", "extract_hint", "kind"):
            if key in body and not isinstance(body[key], str):
                raise ApiError(422, "invalid_tracking_request", f"{key} 必须是字符串", field=key)
        updated = store.override_source(
            admin_main.ADMIN_DB, provider_id, source_id,
            enabled=body.get("enabled"),
            url=body.get("url"),
            label=body.get("label"),
            extract_hint=body.get("extract_hint"),
            kind=body.get("kind"),
            now_iso=_now_iso(),
            allow_loopback=admin_main._tracking_allow_loopback(),
        )
        return JSONResponse({"ok": True, "source": _source_public(updated)})
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc, not_found_code="tracking_source_not_found")


@router.post("/api/tracking/providers/{provider_id}/sources")
async def tracking_create_source(request: Request, provider_id: str) -> JSONResponse:
    admin_main = _main()
    if admin_main._session(request) is None:
        return admin_main._unauthorized()
    try:
        if not _ID_RE.match(provider_id):
            raise ApiError(422, "invalid_tracking_request", "接入方编号非法", field="provider_id")
        body = await _body_object(request)
        _check_fields(body, CUSTOM_SOURCE_FIELDS)
        _require_provider(admin_main, provider_id)
        created = store.create_custom_source(
            admin_main.ADMIN_DB, provider_id, body,
            now_iso=_now_iso(), allow_loopback=admin_main._tracking_allow_loopback(),
        )
        return JSONResponse({"ok": True, "source": _source_public(created)})
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)


@router.get("/api/tracking/runs")
async def tracking_runs(request: Request, limit: int = 20) -> JSONResponse:
    admin_main = _main()
    if admin_main._session(request) is None:
        return admin_main._unauthorized()
    try:
        checked = _validate_limit(limit, default=20)
        return JSONResponse(runs_data(admin_main.ADMIN_DB, limit=checked))
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)


@router.post("/api/tracking/run")
async def tracking_run(request: Request) -> JSONResponse:
    admin_main = _main()
    ctx = admin_main._session(request)
    if ctx is None:
        return admin_main._unauthorized()
    try:
        raw = await request.body()
        body: dict[str, Any] = {}
        if raw and raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise ApiError(422, "invalid_tracking_request", "请求体必须是合法 JSON 对象") from exc
            if not isinstance(parsed, dict):
                raise ApiError(422, "invalid_tracking_request", "请求体必须是 JSON 对象")
            body = parsed
        from server.chat.form_gate import form_validation_error

        invalid = form_validation_error(
            "tracking_run",
            {"provider_id": body.get("provider_id"), "source_id": body.get("source_id")},
        )
        if invalid is not None:
            return invalid
        _check_fields(body, RUN_FILTER_FIELDS)
        provider_id, source_id = _run_filter(
            admin_main, body.get("provider_id"), body.get("source_id")
        )
        confirm_entry, denied = confirm_layer.confirm_gate(
            request, "tracking_run",
            confirm_layer.tracking_target(provider_id, source_id), body,
        )
        if denied is not None:
            return denied
        kwargs: dict[str, Any] = {"trigger": "manual", "triggered_by": admin_main._actor_id(ctx)}
        if provider_id is not None:
            kwargs["provider_id"] = provider_id
        if source_id is not None:
            kwargs["source_id"] = source_id
        runner = admin_main._build_tracking_runner()
        result = await asyncio.to_thread(runner.run_once, **kwargs)
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)
    error_response = _run_error_response(result)
    if error_response is not None:
        return error_response
    confirm_layer.record_write_confirmed(
        request, confirm_entry,
        execution_ref=str((result or {}).get("run_id") or ""),
    )
    return JSONResponse(result)


@router.post("/api/tracking/providers/{provider_id}/sources/{source_id}/retry")
async def tracking_retry_source(request: Request, provider_id: str, source_id: str) -> JSONResponse:
    """M15.10 手动重试单个数据源：只跑路径指定的来源，其他来源不抓取。"""
    admin_main = _main()
    ctx = admin_main._session(request)
    if ctx is None:
        return admin_main._unauthorized()
    try:
        checked_provider, checked_source = _run_filter(admin_main, provider_id, source_id)
        confirm_entry, denied = confirm_layer.confirm_gate(
            request, "tracking_run",
            confirm_layer.tracking_target(checked_provider, checked_source), {},
        )
        if denied is not None:
            return denied
        runner = admin_main._build_tracking_runner()
        result = await asyncio.to_thread(
            runner.run_once,
            trigger="manual",
            triggered_by=admin_main._actor_id(ctx),
            provider_id=checked_provider,
            source_id=checked_source,
        )
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)
    error_response = _run_error_response(result)
    if error_response is not None:
        return error_response
    confirm_layer.record_write_confirmed(
        request, confirm_entry,
        execution_ref=str((result or {}).get("run_id") or ""),
    )
    return JSONResponse({**result, "provider_id": checked_provider, "source_id": checked_source})


@router.get("/api/tracking/proposals")
async def tracking_proposals(
    request: Request,
    status: str | None = None,
    change_type: str | None = None,
    provider_id: str | None = None,
    limit: int = 50,
) -> JSONResponse:
    admin_main = _main()
    if admin_main._session(request) is None:
        return admin_main._unauthorized()
    try:
        checked_limit = _validate_limit(limit, default=50)
        wanted_status = (status or "").strip() or None
        if wanted_status is not None and wanted_status not in PROPOSAL_STATUSES:
            raise ApiError(422, "invalid_tracking_query", "status 只能是 " + " / ".join(PROPOSAL_STATUSES), field="status")
        wanted_type = (change_type or "").strip() or None
        if wanted_type is not None and wanted_type not in analyzer_service.CHANGE_TYPES:
            raise ApiError(422, "invalid_tracking_query", "change_type 只能是 " + " / ".join(analyzer_service.CHANGE_TYPES), field="change_type")
        wanted_provider = (provider_id or "").strip() or None
        if wanted_provider is not None and not _ID_RE.match(wanted_provider):
            raise ApiError(422, "invalid_tracking_query", "provider_id 非法", field="provider_id")
        data = proposal_list_data(
            admin_main.ADMIN_DB,
            status=wanted_status,
            change_type=wanted_type,
            provider_id=wanted_provider,
            limit=checked_limit,
        )
        return JSONResponse(data)
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)


@router.get("/api/tracking/proposals/{proposal_id}")
async def tracking_proposal_detail(request: Request, proposal_id: str) -> JSONResponse:
    admin_main = _main()
    if admin_main._session(request) is None:
        return admin_main._unauthorized()
    try:
        if not _PROPOSAL_ID_RE.match(proposal_id):
            raise ApiError(422, "invalid_tracking_query", "提案编号非法", field="proposal_id")
        data = proposal_detail_data(admin_main.ADMIN_DB, proposal_id)
        if data is None:
            return JSONResponse(
                {"error": "tracking_proposal_not_found", "detail": f"找不到跟踪提案：{proposal_id}"},
                status_code=404,
            )
        return JSONResponse(data)
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc)


@router.patch("/api/tracking/proposals/{proposal_id}")
async def tracking_update_proposal(request: Request, proposal_id: str) -> JSONResponse:
    admin_main = _main()
    ctx = admin_main._session(request)
    if ctx is None:
        return admin_main._unauthorized()
    try:
        if not _PROPOSAL_ID_RE.match(proposal_id):
            raise ApiError(422, "invalid_tracking_query", "提案编号非法", field="proposal_id")
        body = await _body_object(request)
        updates = _validate_proposal_edit(body)
        existing = store.get_proposal(admin_main.ADMIN_DB, proposal_id)
        if existing is None:
            return JSONResponse(
                {"error": "tracking_proposal_not_found", "detail": f"找不到跟踪提案：{proposal_id}"},
                status_code=404,
            )
        denied = _require_proposal_action(admin_main, ctx, existing["proposal"])
        if denied is not None:
            return denied
        updated = store.update_proposal(
            admin_main.ADMIN_DB, proposal_id, updates=updates,
            actor_id=admin_main._actor_id(ctx), now_iso=_now_iso(),
        )
        return JSONResponse(_detail_payload(updated, ok=True))
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc, not_found_code="tracking_proposal_not_found")


async def _decide_proposal(request: Request, proposal_id: str, action: str) -> JSONResponse:
    admin_main = _main()
    ctx = admin_main._session(request)
    if ctx is None:
        return admin_main._unauthorized()
    try:
        if not _PROPOSAL_ID_RE.match(proposal_id):
            raise ApiError(422, "invalid_tracking_query", "提案编号非法", field="proposal_id")
        body = await _body_object(request)
        from server.chat.form_gate import form_validation_error

        invalid = form_validation_error(
            "tracking_proposal_ignore" if action == "ignore" else "tracking_proposal_reject",
            {"proposal_id": proposal_id, "reason": body.get("reason")},
        )
        if invalid is not None:
            return invalid
        reason = _validate_decision_body(body)
        existing = store.get_proposal(admin_main.ADMIN_DB, proposal_id)
        if existing is None:
            return JSONResponse(
                {"error": "tracking_proposal_not_found", "detail": f"找不到跟踪提案：{proposal_id}"},
                status_code=404,
            )
        denied = _require_proposal_action(admin_main, ctx, existing["proposal"])
        if denied is not None:
            return denied
        kind = "tracking_proposal_ignore" if action == "ignore" else "tracking_proposal_reject"
        confirm_entry, denied = confirm_layer.confirm_gate(request, kind, proposal_id, body)
        if denied is not None:
            return denied
        updated = store.decide_proposal(
            admin_main.ADMIN_DB, proposal_id, action=action, reason=reason,
            actor_id=admin_main._actor_id(ctx), now_iso=_now_iso(),
        )
        confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=proposal_id)
        return JSONResponse(_detail_payload(updated, ok=True))
    except ApiError as exc:
        return _json_error(exc)
    except Exception as exc:  # noqa: BLE001
        return _exc_response(exc, not_found_code="tracking_proposal_not_found")


@router.post("/api/tracking/proposals/{proposal_id}/ignore")
async def tracking_ignore_proposal(request: Request, proposal_id: str) -> JSONResponse:
    return await _decide_proposal(request, proposal_id, "ignore")


@router.post("/api/tracking/proposals/{proposal_id}/reject")
async def tracking_reject_proposal(request: Request, proposal_id: str) -> JSONResponse:
    return await _decide_proposal(request, proposal_id, "reject")
