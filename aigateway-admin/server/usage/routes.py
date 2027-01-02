"""身份 / 用量读路由（从 main.py 迁出的 8 条 APIRouter 路由：密钥/组织/字典/主体/用量）。

配置与助手（KEYS_DB / USAGE_DB / usage_summary 别名 / _not_expired /
_key_usage / _rfc3339_unix / _usage_* / _session / _unauthorized / _optional_columns /
_select_columns / _now_iso / EVENT_COLUMNS / _STATUS_CLASSES）经 server.main 动态解析。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from server.usage.events_window import summarize_events_window
from server.usage.key_query import (
    KeyListError,
    _normalize_allowed_models,
    attribution_maps as _attribution_maps,
    key_row_visible as _key_row_visible,
    mask_key_attribution as _mask_key_attribution,
    missing_identity_model as _missing_identity_model,
    query_keys,
)

router = APIRouter()


def _main():
    from server import main

    return main


@router.get("/api/keys")
async def keys(
    request: Request,
    user: str | None = None,
    team: str | None = None,
    org: str | None = None,
    project: str | None = None,
    agent: str | None = None,
    service_account: str | None = None,
    key_type: str | None = Query(None, alias="type"),
) -> JSONResponse:
    """虚拟密钥（M4.2）。只读身份库；签发与吊销走变更文档的 key.create / key.revoke。

    库里只有哈希，这里永远不返回它，也没有明文可返回。四个新列（到期、前缀、创建时间、备注）、展示名与 keys v7
    归属列（user_id / organization_id / team_id / project_id / agent_id / is_service_account）都是后加的列：
    有这一列才带键，没有就不带。支持按归属/类型筛选：`type` = personal / team_member / team / service_account / agent。
    状态在读取时推导，顺序和网关的判定一致：已吊销 → 已过期 → 主体 → 组织。
    近况（最后使用时间、本月用量）从用量库算，算不出来就在 usage 里写明原因，密钥列表本身照常。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        result = query_keys(
            main,
            scope,
            {
                "type": key_type,
                "user": user,
                "team": team,
                "org": org,
                "project": project,
                "agent": agent,
                "service_account": service_account,
            },
        )
    except KeyListError as exc:
        if exc.code == "invalid_parameters":
            return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=422)
        payload = {"error": exc.code}
        if exc.code != "keys_store_not_configured":
            payload["detail"] = exc.detail
        return JSONResponse(payload, status_code=503)
    return JSONResponse(result)


@router.get("/api/keys/{key_id}")
async def key_detail(request: Request, key_id: str) -> JSONResponse:
    """单把密钥详情：与列表同口径的状态、归属、备注、可用模型、近况与活动时间线（脱敏，不含哈希）。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    sql = """
        SELECT k.id, k.enabled,
               k.default_project_id, k.default_application_id, k.default_tool_id,
               COALESCE(k.user_id, k.agent_id, k.team_id, '') AS subject_id,
               CASE WHEN k.user_id IS NOT NULL THEN 'person'
                    WHEN k.agent_id IS NOT NULL THEN 'agent' ELSE 'team' END AS subject_kind,
               CASE WHEN k.user_id IS NOT NULL THEN u.enabled
                    WHEN k.agent_id IS NOT NULL THEN a.enabled
                    ELSE t.enabled END AS subject_enabled,
               COALESCE(k.organization_id, t.organization_id) AS org_id,
               o.kind AS org_kind, o.enabled AS org_enabled, o.name AS org_name,
               CASE WHEN k.user_id IS NOT NULL THEN COALESCE(u.display_name, u.name, u.login_name, u.id)
                    WHEN k.agent_id IS NOT NULL THEN COALESCE(a.name, a.id)
                    ELSE COALESCE(t.name, t.team_alias, t.id) END AS subject_name{key_columns}
        FROM virtual_keys k
        LEFT JOIN users u ON u.id = k.user_id
        LEFT JOIN teams t ON t.id = k.team_id
        LEFT JOIN agents a ON a.id = k.agent_id
        LEFT JOIN organizations o ON o.id = COALESCE(k.organization_id, t.organization_id)
        WHERE k.id = ?
    """
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            key_columns_present = main._optional_columns(conn, "virtual_keys", main._KEY_OPTIONAL_COLUMNS)
            key_columns = main._select_columns("k", key_columns_present)
            row = conn.execute(sql.format(key_columns=key_columns), (key_id,)).fetchone()
            status_maps = main._load_key_status_maps(conn)
            if status_maps is None:
                return JSONResponse({"error": "identity_model_not_ready"}, status_code=503)
            attribution_teams, attribution_projects = _attribution_maps(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)
    if row is None:
        return JSONResponse({"error": "key_not_found"}, status_code=404)
    key = dict(row)
    if "allowed_models" in key:
        key["allowed_models"] = _normalize_allowed_models(key["allowed_models"])
    if "blocked" in key:
        key["blocked"] = bool(key["blocked"])
    if "is_service_account" in key:
        key["is_service_account"] = bool(key["is_service_account"])
    if not scope.get("unrestricted") and not _key_row_visible(main, scope, key):
        return JSONResponse({"error": "key_not_found"}, status_code=404)
    now = datetime.now(timezone.utc)
    key["enabled"] = bool(key["enabled"])
    key["subject_enabled"] = None if key["subject_enabled"] is None else bool(key["subject_enabled"])
    key["org_enabled"] = None if key["org_enabled"] is None else bool(key["org_enabled"])
    key["status"] = main._new_model_key_status(key, status_maps, int(now.timestamp()))
    usage = main._key_usage([key["id"]], now)
    if usage.get("available"):
        last_used = usage.pop("last_used")
        monthly = usage.pop("monthly")
        key["last_used_at"] = last_used.get(key["id"])
        month = monthly.get(key["id"])
        key["month_calls"] = (month or {}).get("calls") or 0
        key["month_tokens_in"] = (month or {}).get("tokens_in") or 0
        key["month_tokens_out"] = (month or {}).get("tokens_out") or 0
    _mask_key_attribution(main, scope, key, attribution_teams, attribution_projects)
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "key": key,
            "usage": usage,
            "timeline": _identity_timeline(
                main, ctx, [key_id], usage_column="virtual_key_id"
            ),
        }
    )


@router.get("/api/organizations")
async def organizations(request: Request) -> JSONResponse:
    """组织（归属字典的第一节）。只读身份库；写入走变更文档的 org.upsert / org.disable。

    三个数量在同一条查询里数出来：名下主体数、经主体挂在该组织下的密钥数、其中主体和密钥都启用的。
    「启用中」是现在能通过认证的把数：密钥启用、主体启用，库里有了到期列还要没过期（过期的密钥认证不了）。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse({"error": "keys_store_not_configured"}, status_code=503)
    scope = main.bindings_module.scope_for_ctx(main, ctx)

    sql = """
        SELECT o.id, o.kind, o.enabled{display},
               (SELECT COUNT(*) FROM organization_memberships om WHERE om.organization_id = o.id) AS subject_count,
               (SELECT COUNT(*) FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id
                 WHERE COALESCE(k.organization_id, t.organization_id) = o.id) AS key_count,
               (SELECT COUNT(*) FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id
                 WHERE COALESCE(k.organization_id, t.organization_id) = o.id AND k.enabled = 1 AND o.enabled = 1{not_expired}) AS enabled_key_count
        FROM organizations o
        ORDER BY o.id
    """
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            # 展示名列与成本中心列是后加的：有这一列才带（null = 有列但没填），没有就不带这个键
            display = main._optional_columns(conn, "organizations", ("name", "cost_center", "contact_name", "contact_email", "models"))
            fragment, expiry_args = main._not_expired(conn, "k", datetime.now(timezone.utc))
            rows = [
                dict(r)
                for r in conn.execute(
                    sql.format(display=main._select_columns("o", display), not_expired=" AND " + fragment),
                    expiry_args,
                ).fetchall()
            ]
            visible_counts: dict[str, tuple[int, int]] = {}
            if not scope.get("unrestricted"):
                org_enabled = {str(r["id"]): bool(r["enabled"]) for r in rows}
                visible_counts = _visible_org_key_counts(
                    main, scope, conn, fragment, expiry_args, org_enabled
                )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not scope.get("unrestricted"):
        rows = [row for row in rows if main.bindings_module.can_see_org(scope, row.get("id"))]
        for row in rows:
            total, enabled_total = visible_counts.get(str(row["id"]), (0, 0))
            row["key_count"] = total
            row["enabled_key_count"] = enabled_total
    for row in rows:
        row["enabled"] = bool(row["enabled"])
        if "models" in row:
            row["models"] = _normalize_allowed_models(row["models"])
    return JSONResponse({"sampled_at": main._now_iso(), "organizations": rows})


@router.get("/api/organizations/{org_id}")
async def organization_detail(request: Request, org_id: str) -> JSONResponse:
    """组织详情：基础信息 + 成员、团队、项目、组织归属密钥与活动时间线（只读身份库 keys v7）。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        conn = _connect_keys(main)
        try:
            optional = main._optional_columns(
                conn, "organizations", ("tenant_id", "name", "cost_center", "contact_name", "contact_email", "models")
            )
            select_org = "id, kind, enabled"
            for column in optional:
                select_org += ", " + column
            org_row = conn.execute(
                f"SELECT {select_org} FROM organizations WHERE id = ?", (org_id,)
            ).fetchone()
            if org_row is None:
                return JSONResponse({"error": "organization_not_found"}, status_code=404)
            organization = dict(org_row)
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            members = [
                dict(row)
                for row in conn.execute(
                    "SELECT om.user_id, om.user_role, om.enabled, u.login_name, u.display_name, "
                    "u.enabled AS user_enabled, u.status AS user_status "
                    "FROM organization_memberships om LEFT JOIN users u ON u.id = om.user_id "
                    "WHERE om.organization_id = ? ORDER BY om.user_id",
                    (org_id,),
                ).fetchall()
            ]
            teams = [
                dict(row)
                for row in conn.execute(
                    "SELECT t.id, t.tenant_id, t.organization_id, t.name, t.team_alias, t.description, t.enabled, "
                    "(SELECT COUNT(*) FROM team_memberships tm WHERE tm.team_id = t.id) AS member_count "
                    "FROM teams t WHERE t.organization_id = ? ORDER BY t.id",
                    (org_id,),
                ).fetchall()
            ]
            projects = [
                dict(row)
                for row in conn.execute(
                    "SELECT p.id, p.tenant_id, p.team_id, p.project_alias, p.name, p.description, p.enabled, "
                    "t.name AS team_name, t.organization_id AS organization_id "
                    "FROM projects p JOIN teams t ON t.id = p.team_id "
                    "WHERE t.organization_id = ? ORDER BY p.id",
                    (org_id,),
                ).fetchall()
            ]
            project_key_counts = _visible_key_counts(main, scope, conn, "project_id")
            team_key_counts = _visible_key_counts(main, scope, conn, "team_id")
            keys_sql = (
                "SELECT k.id, COALESCE(k.user_id, k.agent_id, k.team_id, '') AS subject_id, k.enabled, "
                "k.user_id, k.organization_id, k.team_id, k.project_id, k.agent_id, k.is_service_account, "
                "COALESCE(k.organization_id, t.organization_id) AS _org_id"
                + (
                    ", k.default_project_id AS _default_project_id"
                    if "default_project_id" in main._optional_columns(conn, "virtual_keys", ("default_project_id",))
                    else ""
                )
                + " FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
                "WHERE k.organization_id = ? OR k.team_id IN (SELECT id FROM teams WHERE organization_id = ?) "
                "ORDER BY k.id"
            )
            keys = [
                dict(row)
                for row in conn.execute(keys_sql, (org_id, org_id)).fetchall()
            ]
            attribution_teams, attribution_projects = _attribution_maps(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not main.bindings_module.can_see_org(scope, org_id):
        return JSONResponse({"error": "organization_not_found"}, status_code=404)
    allowed_projects = scope.get("projects") if not scope.get("unrestricted") else None
    if not scope.get("unrestricted"):
        if "display_project_ids" in scope:
            display_ids = set(scope.get("display_project_ids") or [])
        elif allowed_projects is not None:
            display_ids = set(allowed_projects)
        else:
            display_ids = None
        if display_ids is not None:
            projects = [row for row in projects if row["id"] in display_ids]
    visible_keys = []
    for row in keys:
        org_id_for_key = row.pop("_org_id", None)
        default_project_id = row.pop("_default_project_id", None)
        candidate = {**row, "org_id": org_id_for_key}
        if default_project_id is not None:
            candidate["default_project_id"] = default_project_id
        if scope.get("unrestricted") or _key_row_visible(main, scope, candidate):
            visible_keys.append(row)
    keys = visible_keys
    for column in ("enabled",):
        if column in organization:
            organization[column] = bool(organization[column])
    if "models" in organization:
        organization["models"] = _normalize_allowed_models(organization["models"])
    for member in members:
        member["enabled"] = bool(member["enabled"])
        member["user_enabled"] = None if member.get("user_enabled") is None else bool(member["user_enabled"])
    for team in teams:
        team["enabled"] = bool(team["enabled"])
        team["project_count"] = sum(1 for project in projects if project["team_id"] == team["id"])
        team["key_count"] = team_key_counts.get(team["id"], 0)
    for project in projects:
        project["enabled"] = bool(project["enabled"])
        project["key_count"] = project_key_counts.get(project["id"], 0)
        if "models" in project:
            project["models"] = _normalize_allowed_models(project["models"])
    for key in keys:
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key.get("is_service_account"))
        _mask_key_attribution(main, scope, key, attribution_teams, attribution_projects)
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "organization": organization,
            "members": members,
            "teams": teams,
            "projects": projects,
            "keys": keys,
            "timeline": _identity_timeline(main, ctx, [org_id], usage_column="org_id"),
        }
    )


@router.get("/api/dictionary")
async def dictionary(request: Request, kind: str | None = None) -> JSONResponse:
    """归属字典（M1.4）：只保留应用 / 工具两类条目（项目已迁到 projects 表）；写入走 dictionary.upsert / disable。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse({"error": "keys_store_not_configured"}, status_code=503)
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    if kind is not None and kind not in ("application", "tool"):
        return JSONResponse(
            {"error": "invalid_parameters", "detail": "kind 只能是 application / tool"},
            status_code=422,
        )
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            columns = main._optional_columns(conn, "dictionary_entries", ("kind", "id", "tenant_id", "name", "enabled"))
            if len(columns) < 5:
                return JSONResponse(
                    {
                        "error": "dictionary_not_ready",
                        "detail": "身份库还没有归属字典表（dictionary_entries），先运行 admin migrate --keys <path> 补齐",
                    },
                    status_code=503,
                )
            sql = "SELECT kind, id, name, enabled FROM dictionary_entries WHERE kind IN ('application','tool')"
            params: tuple = ()
            if kind is not None:
                sql += " AND kind = ?"
                params = (kind,)
            rows = [dict(r) for r in conn.execute(sql + " ORDER BY kind, id", params).fetchall()]
            counts: dict[tuple[str, str], int] = {}
            for entry_kind, column in (
                ("application", "default_application_id"),
                ("tool", "default_tool_id"),
            ):
                if column not in main._optional_columns(conn, "virtual_keys", (column,)):
                    continue
                for ref in conn.execute(
                    f"SELECT {column} AS value, COUNT(*) AS n FROM virtual_keys WHERE {column} IS NOT NULL GROUP BY {column}"
                ).fetchall():
                    counts[(entry_kind, str(ref["value"]))] = int(ref["n"])
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)
    if not scope.get("unrestricted"):
        rows = []
    for row in rows:
        row["enabled"] = bool(row["enabled"])
        row["default_key_count"] = counts.get((str(row["kind"]), str(row["id"])), 0)
    return JSONResponse({"sampled_at": main._now_iso(), "entries": rows})


@router.get("/api/usage/summary")
async def usage_summary(
    request: Request,
    window_days: str | None = None,
    window_hours: str | None = None,
) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        body = main.summary_usage(
            main.USAGE_DB,
            window_days=window_days,
            window_hours=window_hours,
            offset_minutes=main._usage_offset_minutes(),
            filters=main.bindings_module.scope_filters(scope),
        )
    except main.UsageSummaryError as exc:
        return main._usage_summary_error(exc)
    return JSONResponse(body)


@router.get("/api/usage/summary/window")
async def usage_summary_window(
    request: Request,
    hours: float = Query(24, gt=0, le=24 * 366),
) -> JSONResponse:
    """最近 hours 小时用量事件汇总（滚动窗口，按 UTC 计算，不受统计时区零点影响）。

    只读 usage_events，与 /api/usage/events 同时间窗与数据范围；返回 total / failed（5xx）/
    rejected（仅 401 与 429，与日汇总同定义）/ by_status。归 usage.summary.read，供首页概览读取。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := main._usage_ready()) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    where, args = _events_scope_where(scope, org_key="org_ids")
    try:
        body = summarize_events_window(main.USAGE_DB, hours=hours, where=where, args=args)
    except sqlite3.Error as exc:
        return JSONResponse({"error": "usage_db_unreadable", "detail": str(exc)}, status_code=503)
    return JSONResponse({"sampled_at": main._now_iso(), **body})


def _usage_filters(main, scope, query: dict) -> dict:
    """合并查询过滤与数据范围：同一维度取交集，范围外查询落空（不返回范围外数据）。"""
    merged = {key: value for key, value in query.items() if value not in (None, "")}
    for key, scoped in main.bindings_module.scope_filters(scope).items():
        if scoped == "__no_permission__":
            merged[key] = scoped
            continue
        if key not in merged:
            merged[key] = scoped
            continue
        query_values = merged[key] if isinstance(merged[key], (list, tuple, set)) else [merged[key]]
        scoped_values = scoped if isinstance(scoped, (list, tuple, set)) else [scoped]
        scoped_set = {str(item) for item in scoped_values if str(item)}
        common = [str(item) for item in query_values if str(item) and str(item) in scoped_set]
        merged[key] = common if common else ["__no_permission__"]
    return merged


@router.get("/api/usage/aggregate")
async def usage_aggregate(
    request: Request,
    window_days: str | None = None,
    window_hours: str | None = None,
    from_day: str | None = None,
    to_day: str | None = None,
    group_by: str | None = None,
    org: str | None = None,
    project: str | None = None,
    application: str | None = None,
    key: str | None = None,
    user: str | None = None,
    team: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    limit: str | None = None,
) -> JSONResponse:
    """按日期 / 组织 / 项目 / 应用 / 密钥 / 用户 / 团队 / Agent / 模型 / 服务商多维交叉汇总；只读 usage_daily。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    filters = {
        "org": org, "project": project, "application": application,
        "key": key, "user": user, "team": team, "agent": agent,
        "model": model, "provider": provider, "status": status,
    }
    filters = _usage_filters(main, scope, filters)
    try:
        body = main.aggregate_usage(
            main.USAGE_DB,
            window_days=window_days,
            window_hours=window_hours,
            from_day=from_day,
            to_day=to_day,
            group_by=group_by if group_by not in (None, "") else "org",
            filters=filters,
            limit=50 if limit in (None, "") else limit,
            offset_minutes=main._usage_offset_minutes(),
        )
    except main.UsageSummaryError as exc:
        return main._usage_summary_error(exc)
    return JSONResponse(body)


@router.get("/api/usage/spend")
async def usage_spend(
    request: Request,
    window_days: str | None = None,
    window_hours: str | None = None,
    from_day: str | None = None,
    to_day: str | None = None,
    group_by: str | None = None,
    org: str | None = None,
    project: str | None = None,
    application: str | None = None,
    key: str | None = None,
    user: str | None = None,
    team: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    limit: str | None = None,
) -> JSONResponse:
    """花费估算 Top 榜：按单一维度聚合 usage_daily 并用最新模型价格估算花费，只读。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    from server.system import catalog_governance as catalog_governance

    filters = {
        "org": org, "project": project, "application": application,
        "key": key, "user": user, "team": team, "agent": agent,
        "model": model, "provider": provider, "status": status,
    }
    filters = _usage_filters(main, scope, filters)
    try:
        body = catalog_governance.spend_breakdown(
            main.USAGE_DB,
            main.ADMIN_DB,
            window_days=window_days,
            window_hours=window_hours,
            from_day=from_day,
            to_day=to_day,
            group_by=group_by if group_by not in (None, "") else "agent",
            filters=filters,
            limit=10 if limit in (None, "") else limit,
            offset_minutes=main._usage_offset_minutes(),
            registry_db=main.REGISTRY_DB,
        )
    except main.UsageSummaryError as exc:
        return main._usage_summary_error(exc)
    return JSONResponse({"sampled_at": main._now_iso(), **body})


@router.get("/api/usage/unpriced")
async def usage_unpriced(
    request: Request,
    window_days: str | None = None,
    window_hours: str | None = None,
    from_day: str | None = None,
    to_day: str | None = None,
    group_by: str | None = None,
    reason: str | None = None,
    limit: str | None = None,
) -> JSONResponse:
    """未计价跟踪（M5.9）：缺价格 / 缺令牌数 / 无接入点的调用与占比，可按维度与原因下钻，只读。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    from server.system import catalog_governance as catalog_governance

    try:
        body = catalog_governance.unpriced_breakdown(
            main.USAGE_DB,
            main.ADMIN_DB,
            window_days=window_days,
            window_hours=window_hours,
            from_day=from_day,
            to_day=to_day,
            group_by=group_by if group_by not in (None, "") else "model",
            reason=reason,
            filters=main.bindings_module.scope_filters(scope),
            limit=20 if limit in (None, "") else limit,
            offset_minutes=main._usage_offset_minutes(),
            registry_db=main.REGISTRY_DB,
        )
    except main.UsageSummaryError as exc:
        return main._usage_summary_error(exc)
    return JSONResponse({"sampled_at": main._now_iso(), **body})


@router.get("/api/usage/facets")
async def usage_facets(request: Request) -> JSONResponse:
    """筛选项：日汇总里出现过的组织、模型、密钥、状态码。给下拉框用。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        return JSONResponse(
            main.facet_usage(
                main.USAGE_DB,
                offset_minutes=main._usage_offset_minutes(),
                filters=main.bindings_module.scope_filters(scope),
            )
        )
    except main.UsageSummaryError as exc:
        return main._usage_summary_error(exc)


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class EventsQueryError(Exception):
    """用量事件查询参数不合法；路由与对话工具共用同一口径。"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _events_scope_where(scope, *, org_key: str = "admin_org_ids") -> tuple[list[str], list]:
    """用量事件的数据范围过滤：不受限看全部；受限按组织（默认 admin_org_ids）+ 可选项目集合。"""
    where, args = ["1=1"], []
    if not scope.get("unrestricted"):
        if org_key == "org_ids" or "admin_org_ids" not in scope:
            org_ids = list(scope.get("org_ids") or ([scope["org_id"]] if scope.get("org_id") else []))
        else:
            org_ids = list(scope.get("admin_org_ids") or [])
        if scope.get("invalid") or not org_ids:
            where.append("1 = 0")
        else:
            where.append("org_id IN (" + ",".join("?" for _ in org_ids) + ")")
            args.extend(org_ids)
            if scope.get("projects") is not None:
                projects = list(scope["projects"])
                if projects:
                    where.append("project_id IN (" + ",".join("?" for _ in projects) + ")")
                    args.extend(projects)
                else:
                    where.append("1 = 0")
    return where, args


def _usage_attribution_maps(main) -> tuple[dict, dict, dict | None] | None:
    """团队 / 项目 / 密钥到所属组织的映射；身份库不可用或缺表返回 None（不改动事件行）。"""
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if not {"teams", "projects"}.issubset(tables):
                return None
            teams, projects = _attribution_maps(conn)
            key_orgs: dict[str, str | None] | None = None
            if "virtual_keys" in tables:
                key_orgs = {}
                for row in conn.execute(
                    "SELECT k.id, COALESCE(k.organization_id, t.organization_id) AS organization_id "
                    "FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id"
                ).fetchall():
                    key_orgs[str(row["id"])] = row["organization_id"]
            return teams, projects, key_orgs
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _mask_usage_row_attribution(
    scope,
    row: dict,
    teams: dict[str, str | None],
    projects: dict[str, str | None],
    key_orgs: dict[str, str | None] | None,
) -> None:
    """受限角色用量事件行隐藏 admin_org_ids 可见范围外的团队/项目/主体/密钥标识，计数不变。"""
    if not isinstance(scope, dict) or scope.get("unrestricted"):
        return
    raw_admin = (
        scope.get("admin_org_ids")
        if "admin_org_ids" in scope
        else (scope.get("org_ids") or ([scope.get("org_id")] if scope.get("org_id") else []))
    )
    admin_org_ids = {str(item) for item in (raw_admin or []) if item}
    projects_scope = scope.get("projects")
    allowed_projects = None if projects_scope is None else {str(item) for item in projects_scope}

    def team_visible(team_id) -> bool:
        org = teams.get(str(team_id))
        return org is not None and str(org) in admin_org_ids

    def project_visible(project_id) -> bool:
        if str(project_id) not in projects:
            return True
        org = projects.get(str(project_id))
        if org is None or str(org) not in admin_org_ids:
            return False
        if allowed_projects is not None and str(project_id) not in allowed_projects:
            return False
        return True

    team_id = row.get("team_id")
    if team_id and not team_visible(team_id):
        row["team_id"] = None
    project_id = row.get("project_id")
    if project_id and not project_visible(project_id):
        row["project_id"] = None
    default_project_id = row.get("default_project_id")
    if default_project_id and not project_visible(default_project_id):
        row["default_project_id"] = None
    if str(row.get("subject_kind") or "") == "team":
        subject_id = row.get("subject_id")
        if subject_id and not team_visible(subject_id):
            row["subject_id"] = None
    key_id = row.get("virtual_key_id")
    if key_id and key_orgs is not None:
        key_org = key_orgs.get(str(key_id))
        if key_org is None or str(key_org) not in admin_org_ids:
            row["virtual_key_id"] = None


def _mask_usage_rows_attribution(main, scope, rows: list[dict]) -> None:
    if not isinstance(scope, dict) or scope.get("unrestricted") or not rows:
        return
    maps = _usage_attribution_maps(main)
    if maps is None:
        return
    teams, projects, key_orgs = maps
    for row in rows:
        _mask_usage_row_attribution(scope, row, teams, projects, key_orgs)


def _mask_restricted_key_projects(main, scope, rows: list[dict]) -> None:
    """受限角色读取用量事件时裁剪不可见项目的 key_project_id（#280 设计补充）。

    `org_admin` 是唯一受限的 `usage.events.read` 角色；非受限 scope 原始返回。
    可见项目与项目展示口径对齐：项目存在、所属团队启用且团队组织在绑定组织内；
    若 scope 另含项目级限定，项目还须在限定集合内。身份库缺失/不可读/缺表或
    任何无法确认归属的值一律清空为 null（失败关闭），不改行集合与计数。
    """
    if not isinstance(scope, dict) or scope.get("unrestricted") or not rows:
        return
    visible: set[str] = set()
    org_ids = [str(item) for item in (scope.get("org_ids") or ([scope["org_id"]] if scope.get("org_id") else [])) if item]
    if not scope.get("invalid") and org_ids and main.KEYS_DB and Path(main.KEYS_DB).exists():
        try:
            conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if {"projects", "teams"}.issubset(tables):
                    placeholders = ",".join("?" for _ in org_ids)
                    visible = {
                        str(row[0])
                        for row in conn.execute(
                            "SELECT DISTINCT p.id FROM projects p JOIN teams t ON t.id = p.team_id "
                            f"WHERE t.enabled = 1 AND t.organization_id IN ({placeholders})",
                            org_ids,
                        ).fetchall()
                    }
            finally:
                conn.close()
        except sqlite3.Error:
            visible = set()
    limited = scope.get("projects")
    if limited is not None:
        visible &= {str(item) for item in limited if item}
    for row in rows:
        key_project = row.get("key_project_id")
        if key_project is not None and str(key_project) not in visible:
            row["key_project_id"] = None


def _event_columns_sql(main) -> str:
    """固定列清单；老用量库缺新列时以 NULL 别名占位，不拦读取。"""
    conn = sqlite3.connect(f"file:{main.USAGE_DB}?mode=ro", uri=True, timeout=5)
    try:
        present = {row[1] for row in conn.execute("PRAGMA table_info(usage_events)").fetchall()}
    finally:
        conn.close()
    # 新增的可空列允许缺列按 NULL 读（#352 的 MCP 计数列、#279 的上游尝试与半开探测列、
    # #98 的三归属来源列、#280 的密钥归属类别与密钥项目列）；其余既有列缺失仍按失败关闭报错。
    optional = {
        "mcp_tool_calls", "mcp_rounds", "upstream_attempts", "circuit_probe",
        "project_source", "application_source", "tool_source",
        "key_type", "key_project_id",
    }
    return ", ".join(
        name if name in present or name not in optional else f"NULL AS {name}"
        for name in main.EVENT_COLUMNS
    )


def _mcp_calls_for_request(main, request_id: str) -> list[dict]:
    """按请求取 MCP 工具调用明细；老用量库缺表时按空列表返回。"""
    conn = None
    try:
        conn = sqlite3.connect(f"file:{main.USAGE_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_tool_calls'"
        ).fetchone()
        if exists is None:
            return []
        rows = conn.execute(
            "SELECT call_index, round, server_name, tool_name, outcome, duration_ms "
            "FROM mcp_tool_calls WHERE request_id = ? ORDER BY call_index",
            (request_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


@router.get("/api/usage/events/summary")
async def usage_events_summary(
    request: Request,
    hours: float = Query(24, gt=0, le=24 * 366),
) -> JSONResponse:
    """最近 hours 小时用量事件汇总（滚动窗口，按 UTC 计算，不受统计时区零点影响）。

    只读 usage_events，与 /api/usage/events 同时间窗与数据范围；一次 GROUP BY status_code
    算出 total / failed（5xx）/ rejected（仅 401 与 429，与日汇总同定义；既有
    /api/usage/events 的 rejected 仍按 4xx，两者口径不同）/ by_status。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := main._usage_ready()) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    where, args = _events_scope_where(scope)
    try:
        body = summarize_events_window(main.USAGE_DB, hours=hours, where=where, args=args)
    except sqlite3.Error as exc:
        return JSONResponse({"error": "usage_db_unreadable", "detail": str(exc)}, status_code=503)
    return JSONResponse({"sampled_at": main._now_iso(), **body})


def _normalize_event_time(raw) -> str | None:
    """把 from/to 统一成落库用的 UTC 秒级文本；闭开区间由调用方按 >= / < 比较。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _events_filters_where(
    main,
    *,
    hours: float = 24,
    start: str | None = None,
    end: str | None = None,
    org: str | None = None,
    project: str | None = None,
    subject: str | None = None,
    key: str | None = None,
    model: str | None = None,
    status: str | None = None,
    request_id: str | None = None,
    use_time_window: bool = True,
) -> tuple[list[str], list]:
    where: list[str] = []
    args: list = []
    start_text = _normalize_event_time(start)
    end_text = _normalize_event_time(end)
    if use_time_window:
        if start_text or end_text:
            if start_text:
                where.append("ts >= ?")
                args.append(start_text)
            if end_text:
                where.append("ts < ?")
                args.append(end_text)
        else:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
            where.append("ts >= ?")
            args.append(cutoff)
    for column, value in (
        ("org_id", org), ("project_id", project), ("subject_id", subject),
        ("virtual_key_id", key), ("model", model),
    ):
        if value:
            where.append(f"{column} = ?")
            args.append(value)
    if status:
        status_text = str(status)
        if status_text in main._STATUS_CLASSES:
            low = main._STATUS_CLASSES[status_text]
            where.append("status_code >= ? AND status_code < ?")
            args.extend([low, low + 100])
        elif status_text.isdigit():
            where.append("status_code = ?")
            args.append(int(status_text))
        else:
            raise EventsQueryError("invalid_status", "状态要是 2xx / 4xx / 5xx 或具体状态码")
    if request_id is not None and str(request_id) != "":
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.match(request_id):
            raise EventsQueryError("invalid_request_id", "request_id 形状不合法")
        where.append("request_id = ?")
        args.append(request_id)
    return where, args


def query_usage_events(
    main,
    scope,
    *,
    hours: float = 24,
    start: str | None = None,
    end: str | None = None,
    org: str | None = None,
    project: str | None = None,
    subject: str | None = None,
    key: str | None = None,
    model: str | None = None,
    status: str | None = None,
    request_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    use_time_window: bool = True,
) -> dict:
    """用量事件共享查询：范围、筛选、固定列、排序、汇总与分页口径只此一份。"""
    scope_where, scope_args = _events_scope_where(scope)
    filter_where, filter_args = _events_filters_where(
        main,
        hours=hours,
        start=start,
        end=end,
        org=org,
        project=project,
        subject=subject,
        key=key,
        model=model,
        status=status,
        request_id=request_id,
        use_time_window=use_time_window,
    )
    where = scope_where + filter_where
    args = scope_args + filter_args
    clause = " AND ".join(where)
    totals = main._usage_query(
        f"""SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END) AS failed,
                   SUM(CASE WHEN status_code >= 400 AND status_code < 500 THEN 1 ELSE 0 END) AS rejected,
                   SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out
            FROM usage_events WHERE {clause}""",
        args,
    )[0]
    rows = main._usage_query(
        f"SELECT {_event_columns_sql(main)} FROM usage_events WHERE {clause} ORDER BY ts DESC, request_id LIMIT ? OFFSET ?",
        [*args, limit, offset],
    )
    failed = totals["failed"] or 0
    # 按具体 5xx 状态码定位时只返回该状态码的事件，类别失败汇总记 0（与查询契约一致）。
    if status is not None and str(status).isdigit() and int(str(status)) >= 500:
        failed = 0
    _mask_usage_rows_attribution(main, scope, rows)
    _mask_restricted_key_projects(main, scope, rows)
    return {
        "total": totals["total"] or 0,
        "failed": failed,
        "rejected": totals["rejected"] or 0,
        "tokens_in": totals["tokens_in"] or 0,
        "tokens_out": totals["tokens_out"] or 0,
        "limit": limit,
        "offset": offset,
        "rows": rows,
    }


@router.get("/api/usage/events")
async def usage_events(
    request: Request,
    hours: float = Query(24, gt=0, le=24 * 366),
    start: str | None = Query(None, alias="from", min_length=10),
    end: str | None = Query(None, alias="to", min_length=10),
    org: str | None = None,
    project: str | None = None,
    subject: str | None = None,
    key: str | None = None,
    model: str | None = None,
    status: str | None = None,
    request_id: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> JSONResponse:
    """按时间、请求编号、组织、项目、主体、密钥、模型、状态码筛选用量事件，新到旧。

    时间：给了 from/to 就按闭开区间 [from, to)，否则按最近 hours 小时。
    状态：2xx / 4xx / 5xx 表示一类，其余必须是具体状态码。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := main._usage_ready()) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        result = query_usage_events(
            main,
            scope,
            hours=hours,
            start=start,
            end=end,
            org=org,
            project=project,
            subject=subject,
            key=key,
            model=model,
            status=status,
            request_id=request_id,
            limit=limit,
            offset=offset,
        )
    except EventsQueryError as exc:
        return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=422)
    except sqlite3.Error as exc:
        return JSONResponse({"error": "usage_db_unreadable", "detail": str(exc)}, status_code=503)
    return JSONResponse({"sampled_at": main._now_iso(), **result})




def _rejected_by_request(main, request_id: str) -> dict | None:
    """按 request_id 查最近一条被拒记录；表不存在/不可读返回 None，不影响用量事件查询。"""
    conn = None
    try:
        conn = sqlite3.connect(f"file:{main.USAGE_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rejected_requests'"
        ).fetchone()
        if exists is None:
            return None
        row = conn.execute(
            "SELECT ts, request_id, path, status_code, reason, key_prefix, detail "
            "FROM rejected_requests WHERE request_id = ? ORDER BY id DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


@router.get("/api/usage/events/by-request/{request_id}")
async def usage_event_by_request(request: Request, request_id: str) -> JSONResponse:
    """按 request_id 查单条用量事件、被拒记录与费用估算；异步落库查不到时字段为 None 供页面重试。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := main._usage_ready()) is not None:
        return resp
    if not _REQUEST_ID_RE.match(request_id):
        return JSONResponse({"error": "invalid_request_id", "detail": "request_id 形状不合法"}, status_code=422)
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        result = query_usage_events(
            main,
            scope,
            request_id=request_id,
            limit=1,
            offset=0,
            use_time_window=False,
        )
    except EventsQueryError as exc:
        return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=422)
    except sqlite3.Error as exc:
        return JSONResponse({"error": "usage_db_unreadable", "detail": str(exc)}, status_code=503)
    rows = result["rows"]
    event = rows[0] if rows else None
    estimated_cost = None
    if event is not None:
        estimated_cost = main.catalog_governance_module.estimate_usage_cost(
            main.ADMIN_DB,
            event.get("model"),
            event.get("tokens_in"),
            event.get("tokens_out"),
            event.get("cached_tokens"),
            endpoint_id=event.get("endpoint_id"),
            ts=event.get("ts"),
        )
    # 被拒表没有组织列，只对不受数据范围限制的账号返回，避免跨组织泄露。
    rejected = _rejected_by_request(main, request_id) if scope.get("unrestricted") else None
    mcp_calls = _mcp_calls_for_request(main, request_id) if event is not None else []
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "event": event,
            "rejected": rejected,
            "estimated_cost": estimated_cost,
            "mcp_calls": mcp_calls,
        }
    )


# ─── keys v7 新身份模型：用户 / 团队 / 项目只读路由 ────────────────────────────


def _identity_model_ready(main, conn) -> JSONResponse | None:
    missing = _missing_identity_model(main, conn)
    if not missing:
        return None
    return JSONResponse(
        {
            "error": "identity_model_not_ready",
            "detail": "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐",
        },
        status_code=503,
    )


def _keys_store_guard(main):
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse({"error": "keys_store_not_configured"}, status_code=503)
    return None


def _connect_keys(main):
    conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


_KEY_COUNT_GROUPS = {
    "project_id": "k.project_id",
    "team_id": "k.team_id",
}


def _default_project_column(main, conn) -> str:
    """#98 默认归属列老库可能没有：有列才选，供 _key_row_visible 回退口径使用。"""
    if "default_project_id" in main._optional_columns(conn, "virtual_keys", ("default_project_id",)):
        return ", k.default_project_id"
    return ""


def _visible_key_counts(main, scope, conn, column: str) -> dict[str, int]:
    """按项目 / 团队统计当前范围可见的密钥数。

    不受限角色数全部引用；受限角色用密钥列表同一 _key_row_visible 口径逐把判定，
    不泄露不可见密钥的存在性或计数（#143 AC-4）。
    """
    if column not in _KEY_COUNT_GROUPS:
        raise ValueError(f"unsupported key count column: {column}")
    group_expr = _KEY_COUNT_GROUPS[column]
    base = f"FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id WHERE {group_expr} IS NOT NULL"
    if scope.get("unrestricted"):
        return {
            row["key_group"]: int(row["n"] or 0)
            for row in conn.execute(
                f"SELECT {group_expr} AS key_group, COUNT(*) AS n {base} GROUP BY {group_expr}"
            ).fetchall()
        }
    counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT k.id, k.project_id, k.organization_id, k.team_id, "
        f"COALESCE(k.organization_id, t.organization_id) AS org_id, {group_expr} AS key_group"
        f"{_default_project_column(main, conn)} {base}"
    ).fetchall():
        key_row = dict(row)
        if _key_row_visible(main, scope, key_row):
            counts[key_row["key_group"]] = counts.get(key_row["key_group"], 0) + 1
    return counts


def _visible_org_key_counts(
    main, scope, conn, fragment: str, expiry_args: list, org_enabled: dict[str, bool]
) -> dict[str, tuple[int, int]]:
    """受限角色组织列表的密钥计数：按可见密钥重算总数与启用中数（密钥启用、组织启用且未过期）。"""
    counts: dict[str, tuple[int, int]] = {}
    for row in conn.execute(
        "SELECT k.id, k.enabled, k.project_id, k.organization_id, k.team_id, "
        f"COALESCE(k.organization_id, t.organization_id) AS org_id, ({fragment}) AS not_expired"
        f"{_default_project_column(main, conn)} "
        "FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id",
        tuple(expiry_args),
    ).fetchall():
        key_row = dict(row)
        if not _key_row_visible(main, scope, key_row):
            continue
        org_id = str(key_row.get("org_id") or "")
        if not org_id:
            continue
        total, enabled_total = counts.get(org_id, (0, 0))
        total += 1
        if key_row["enabled"] and org_enabled.get(org_id, False) and bool(key_row["not_expired"]):
            enabled_total += 1
        counts[org_id] = (total, enabled_total)
    return counts


def _visible_user_key_counts(main, scope, conn) -> dict[str, dict[str, int]]:
    """受限角色用户列表/详情的密钥计数：按可见密钥（_key_row_visible）重算总数与启用中数。"""
    counts: dict[str, tuple[int, int]] = {}
    for row in conn.execute(
        "SELECT k.id, k.enabled, k.user_id, k.project_id, k.organization_id, k.team_id, "
        f"COALESCE(k.organization_id, t.organization_id) AS org_id{_default_project_column(main, conn)} "
        "FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id WHERE k.user_id IS NOT NULL"
    ).fetchall():
        key_row = dict(row)
        if not _key_row_visible(main, scope, key_row):
            continue
        user_id = str(key_row["user_id"])
        total, enabled_total = counts.get(user_id, (0, 0))
        total += 1
        if key_row["enabled"]:
            enabled_total += 1
        counts[user_id] = (total, enabled_total)
    return {
        user_id: {"key_count": total, "enabled_key_count": enabled_total}
        for user_id, (total, enabled_total) in counts.items()
    }


def _user_visibility_ok(scope, org_ids: list[str]) -> bool:
    if scope.get("unrestricted"):
        return True
    return any(scope_bindings_ok(scope, org_id) for org_id in org_ids)


def scope_bindings_ok(scope, org_id: str | None) -> bool:
    from server.auth import bindings as bindings_module

    return bindings_module.can_see_org(scope, org_id)


def _team_visibility_ok(scope, organization_id: str | None) -> bool:
    if scope.get("unrestricted"):
        return True
    return scope_bindings_ok(scope, organization_id)


def _load_user_bundle(main, conn):
    users = [
        dict(row)
        for row in conn.execute(
            "SELECT id, tenant_id, kind, login_name, display_name, enabled, status FROM users ORDER BY id"
        ).fetchall()
    ]
    memberships: dict[str, list[dict]] = {}
    for row in conn.execute(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY organization_id"
    ).fetchall():
        memberships.setdefault(row["user_id"], []).append(dict(row))
    team_members: dict[str, list[dict]] = {}
    for row in conn.execute(
        "SELECT team_id, user_id, role, enabled FROM team_memberships ORDER BY team_id"
    ).fetchall():
        team_members.setdefault(row["user_id"], []).append(dict(row))
    key_counts: dict[str, dict] = {}
    if "user_id" in main._optional_columns(conn, "virtual_keys", ("user_id",)):
        for row in conn.execute(
            "SELECT user_id, COUNT(*) AS key_count, SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_key_count FROM virtual_keys WHERE user_id IS NOT NULL GROUP BY user_id"
        ).fetchall():
            key_counts[str(row["user_id"])] = {
                "key_count": int(row["key_count"] or 0),
                "enabled_key_count": int(row["enabled_key_count"] or 0),
            }
    return users, memberships, team_members, key_counts


def _user_payload(user: dict, orgs: list[dict], teams: list[dict], counts: dict) -> dict:
    return {
        **user,
        "enabled": bool(user["enabled"]),
        "org_ids": [m["organization_id"] for m in orgs],
        "team_ids": [m["team_id"] for m in teams],
        "key_count": counts.get("key_count", 0),
        "enabled_key_count": counts.get("enabled_key_count", 0),
    }


def _bound_visible_orgs(scope, orgs: list[dict]) -> list[dict]:
    return [m for m in orgs if scope_bindings_ok(scope, m["organization_id"])]


def _bound_visible_teams(scope, teams: list[dict], team_orgs: dict[str, str | None]) -> list[dict]:
    return [
        m for m in teams
        if team_orgs.get(str(m["team_id"])) and scope_bindings_ok(scope, team_orgs.get(str(m["team_id"])))
    ]


def _audit_read_allowed(main, ctx) -> bool:
    role = main._role_of(ctx.get("account_id"))
    bound = False
    if role in ("org_admin", "org_member"):
        try:
            bound = main.bindings_module.bound_ok(main, ctx.get("account_id"))
        except Exception:
            bound = False
    try:
        return bool(main.evaluate(role, "audit.read", bound=bound).allowed)
    except Exception:
        return False


def _change_matches(change_id: str, targets: set[str]) -> bool:
    if change_id in targets:
        return True
    if "@" in change_id:
        return any(part in targets for part in change_id.split("@"))
    return False


def _action_allowed(main, ctx, action: str) -> bool:
    role = main._role_of(ctx.get("account_id"))
    bound = False
    if role in ("org_admin", "org_member"):
        try:
            bound = main.bindings_module.bound_ok(main, ctx.get("account_id"))
        except Exception:
            bound = False
    try:
        return bool(main.evaluate(role, action, bound=bound).allowed)
    except Exception:
        return False


def _timeline_scope(main, ctx) -> dict | None:
    """详情时间线的数据范围：不受限内部角色返回 None；受限角色返回绑定范围。"""
    try:
        scope = main.bindings_module.scope_for_ctx(main, ctx)
    except Exception:
        return {"invalid": True, "org_ids": []}
    return None if scope.get("unrestricted") else scope


def _timeline_org_ids(scope: dict) -> list[str]:
    if scope.get("invalid"):
        return []
    org_ids = list(scope.get("admin_org_ids") or [])
    if not org_ids and scope.get("org_id"):
        org_ids = [str(scope["org_id"])]
    return org_ids


def _timeline_change_events(main, target_set: set[str], org_ids: list[str] | None) -> list[dict]:
    """变更审计：受限范围按 admin_changes.scope 逗号精确匹配绑定组织，先过滤再取最近 200 条。"""
    events: list[dict] = []
    reg = main.REGISTRY_DB
    if not reg or not Path(reg).exists():
        return events
    try:
        conn = sqlite3.connect(f"file:{reg}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "admin_changes" not in tables:
                return events
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(admin_changes)")}
            where, args = "", []
            if org_ids is not None:
                if "scope" not in columns or not org_ids:
                    return events
                clauses = []
                for org_id in org_ids:
                    clauses.append("instr(',' || COALESCE(scope, '') || ',', ',' || ? || ',') > 0")
                    args.append(org_id)
                where = " WHERE (" + " OR ".join(clauses) + ")"
            select = "change_id, ts, actor, reason, result, ops_json"
            if "changes_json" in columns:
                select += ", changes_json"
            if "category" in columns:
                select += ", category"
            for row in conn.execute(
                f"SELECT {select} FROM admin_changes{where} ORDER BY ts DESC, rowid DESC LIMIT 200",
                args,
            ).fetchall():
                raw_changes = row["changes_json"] if "changes_json" in row.keys() else ""
                try:
                    changes = json.loads(raw_changes or "[]")
                except ValueError:
                    changes = []
                if not any(
                    isinstance(change, dict)
                    and _change_matches(str(change.get("id") or ""), target_set)
                    for change in (changes if isinstance(changes, list) else [])
                ):
                    continue
                try:
                    ops = json.loads(row["ops_json"] or "[]")
                except ValueError:
                    ops = []
                events.append(
                    {
                        "source": "change",
                        "ts": row["ts"],
                        "change_id": row["change_id"],
                        "category": row["category"] if "category" in row.keys() else "config",
                        "actor": row["actor"],
                        "reason": row["reason"],
                        "result": row["result"],
                        "ops": [
                            str(item.get("op"))
                            for item in ops
                            if isinstance(item, dict) and item.get("op")
                        ],
                    }
                )
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return events


def _timeline_auth_events(main, auth_user_id: str | None, org_ids: list[str] | None) -> list[dict]:
    """认证事件：受限范围只保留绑定组织启用成员作为操作人或目标的事件，先过滤再取最近 20 条。"""
    events: list[dict] = []
    if not auth_user_id or not main.ADMIN_DB or not Path(main.ADMIN_DB).exists():
        return events
    member_ids: list[str] | None = None
    if org_ids is not None:
        try:
            member_ids = main.bindings_module.org_member_ids(main, org_ids)
        except Exception:
            return events
        if not member_ids:
            return events
    try:
        conn = sqlite3.connect(f"file:{main.ADMIN_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "admin_auth_events" not in tables:
                return events
            sql = (
                "SELECT ts, event, actor_id, result, method FROM admin_auth_events "
                "WHERE (target_account_id = ? OR actor_id = ?)"
            )
            args: list = [auth_user_id, auth_user_id]
            if member_ids is not None:
                placeholders = ",".join("?" for _ in member_ids)
                sql += f" AND (actor_id IN ({placeholders}) OR target_account_id IN ({placeholders}))"
                args.extend(member_ids)
                args.extend(member_ids)
            sql += " ORDER BY ts DESC, id DESC LIMIT 20"
            for row in conn.execute(sql, args).fetchall():
                events.append(
                    {
                        "source": "auth",
                        "ts": row["ts"],
                        "event": row["event"],
                        "actor_id": row["actor_id"],
                        "result": row["result"],
                        "method": row["method"],
                    }
                )
        finally:
            conn.close()
    except sqlite3.Error:
        return events
    return events


def _timeline_usage_events(main, target: str, usage_column: str, scope: dict | None) -> list[dict]:
    """用量事件：受限范围按组织与可选项目范围先过滤再取最近 20 条；缺所需列时不返回。"""
    events: list[dict] = []
    if not main.USAGE_DB or not Path(main.USAGE_DB).exists():
        return events
    try:
        conn = sqlite3.connect(f"file:{main.USAGE_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(usage_events)")}
            if usage_column not in columns or "request_id" not in columns:
                return events
            sql = (
                "SELECT request_id, ts, model, status_code, tokens_in, tokens_out, virtual_key_id "
                f"FROM usage_events WHERE {usage_column} = ?"
            )
            args: list = [target]
            if scope is not None:
                org_ids = _timeline_org_ids(scope)
                required = {"org_id"} | ({"project_id"} if scope.get("projects") is not None else set())
                if not org_ids or not required.issubset(columns):
                    return events
                where, where_args = _events_scope_where(scope)
                sql += " AND " + " AND ".join(where)
                args.extend(where_args)
            sql += " ORDER BY ts DESC LIMIT 20"
            for row in conn.execute(sql, args).fetchall():
                events.append(
                    {
                        "source": "usage",
                        "ts": row["ts"],
                        "request_id": row["request_id"],
                        "model": row["model"],
                        "status_code": row["status_code"],
                        "tokens_in": row["tokens_in"],
                        "tokens_out": row["tokens_out"],
                        "virtual_key_id": row["virtual_key_id"],
                    }
                )
        finally:
            conn.close()
    except sqlite3.Error:
        return events
    if scope is not None:
        _mask_usage_rows_attribution(main, scope, events)
    return events


def _identity_timeline(
    main,
    ctx,
    targets: list[str],
    *,
    usage_column: str | None = None,
    auth_user_id: str | None = None,
    limit: int = 20,
) -> list[dict]:
    """实体活动时间线：变更审计（按实体 id 匹配）+ 认证事件 + 用量事件，新到旧。

    各来源先按读取权限与数据范围在取数时过滤，再合并取最近 limit 条。
    """
    events: list[dict] = []
    target_set = {str(item) for item in targets if item}
    if not target_set:
        return events
    scope = _timeline_scope(main, ctx)
    org_ids: list[str] | None = None
    if scope is not None:
        org_ids = _timeline_org_ids(scope)
        if not org_ids:
            return events
    audit_allowed = _action_allowed(main, ctx, "audit.read")
    usage_allowed = _action_allowed(main, ctx, "usage.events.read")
    if audit_allowed:
        events.extend(_timeline_change_events(main, target_set, org_ids))
        events.extend(_timeline_auth_events(main, auth_user_id, org_ids))
    if usage_allowed and usage_column:
        events.extend(_timeline_usage_events(main, targets[0], usage_column, scope))
    events.sort(key=lambda item: str(item.get("ts") or ""), reverse=True)
    return events[:limit]


@router.get("/api/users")
async def users(
    request: Request,
    org: str | None = None,
    team: str | None = None,
    status: str | None = None,
    q: str | None = None,
) -> JSONResponse:
    """内部用户列表（只读身份库 keys v7 users + 组织/团队成员关系）。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    if status is not None and status not in ("invited", "active", "disabled"):
        return JSONResponse(
            {"error": "invalid_parameters", "detail": "status 只能是 invited / active / disabled"},
            status_code=422,
        )
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    bounded = not scope.get("unrestricted")
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            raw_users, memberships, team_members, key_counts = _load_user_bundle(main, conn)
            team_orgs: dict[str, str | None] = {}
            visible_user_key_counts: dict[str, dict[str, int]] = {}
            if bounded:
                team_orgs = {
                    str(row["id"]): row["organization_id"]
                    for row in conn.execute("SELECT id, organization_id FROM teams").fetchall()
                }
                visible_user_key_counts = _visible_user_key_counts(main, scope, conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    needle = q.strip().lower() if q else ""
    rows = []
    for user in raw_users:
        all_orgs = memberships.get(user["id"], [])
        orgs = all_orgs
        teams = team_members.get(user["id"], [])
        if org and not any(m["organization_id"] == org for m in orgs):
            continue
        if team and not any(m["team_id"] == team for m in teams):
            continue
        if status and user["status"] != status:
            continue
        if needle and needle not in " ".join(
            str(v or "") for v in (user["id"], user["login_name"], user["display_name"])
        ).lower():
            continue
        if not _user_visibility_ok(scope, [m["organization_id"] for m in all_orgs]):
            continue
        if bounded:
            orgs = _bound_visible_orgs(scope, all_orgs)
            teams = _bound_visible_teams(scope, teams, team_orgs)
        counts = (
            key_counts.get(user["id"], {})
            if scope.get("unrestricted")
            else visible_user_key_counts.get(user["id"], {})
        )
        rows.append(_user_payload(user, orgs, teams, counts))
    return JSONResponse({"sampled_at": main._now_iso(), "users": rows})


@router.get("/api/users/{user_id}")
async def user_detail(request: Request, user_id: str) -> JSONResponse:
    """用户详情：基础信息、组织/团队成员关系、名下密钥（脱敏，不含哈希）。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            raw_users, memberships, team_members, key_counts = _load_user_bundle(main, conn)
            default_project_column = (
                ", k.default_project_id AS _default_project_id"
                if "default_project_id" in main._optional_columns(conn, "virtual_keys", ("default_project_id",))
                else ""
            )
            keys = [
                dict(row)
                for row in conn.execute(
                    "SELECT k.id, COALESCE(k.user_id, k.agent_id, k.team_id, '') AS subject_id, k.enabled, "
                    "k.organization_id, k.team_id, k.project_id, k.agent_id, k.is_service_account, "
                    "COALESCE(k.organization_id, t.organization_id) AS _org_id"
                    + default_project_column
                    + " FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id WHERE k.user_id = ? ORDER BY k.id",
                    (user_id,),
                ).fetchall()
            ]
            org_names = {
                row["id"]: row["name"]
                for row in conn.execute("SELECT id, name FROM organizations").fetchall()
            } if "name" in main._optional_columns(conn, "organizations", ("name",)) else {}
            team_names = {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM teams").fetchall()}
            team_orgs = {
                str(row["id"]): row["organization_id"]
                for row in conn.execute("SELECT id, organization_id FROM teams").fetchall()
            }
            attribution_teams, attribution_projects = _attribution_maps(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    user = next((u for u in raw_users if u["id"] == user_id), None)
    orgs = memberships.get(user_id, [])
    if user is None or not _user_visibility_ok(scope, [m["organization_id"] for m in orgs]):
        return JSONResponse({"error": "user_not_found"}, status_code=404)
    teams = team_members.get(user_id, [])
    if not scope.get("unrestricted"):
        orgs = _bound_visible_orgs(scope, orgs)
        teams = _bound_visible_teams(scope, teams, team_orgs)
    for org in orgs:
        org["organization_name"] = org_names.get(org["organization_id"])
    for team in teams:
        team["team_name"] = team_names.get(team["team_id"])
    visible_keys = []
    for key in keys:
        org_id_for_key = key.pop("_org_id", None)
        default_project_id = key.pop("_default_project_id", None)
        candidate = {**key, "org_id": org_id_for_key}
        if default_project_id is not None:
            candidate["default_project_id"] = default_project_id
        if not scope.get("unrestricted") and not _key_row_visible(main, scope, candidate):
            continue
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
        _mask_key_attribution(main, scope, key, attribution_teams, attribution_projects)
        visible_keys.append(key)
    keys = visible_keys
    if scope.get("unrestricted"):
        user_counts = key_counts.get(user_id, {})
    else:
        user_counts = {
            "key_count": len(keys),
            "enabled_key_count": sum(1 for key in keys if key["enabled"]),
        }
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "user": _user_payload(user, orgs, teams, user_counts),
            "organizations": orgs,
            "teams": teams,
            "keys": keys,
            "timeline": _identity_timeline(
                main,
                ctx,
                [user_id],
                usage_column="user_id",
                auth_user_id=user_id,
            ),
        }
    )


@router.get("/api/teams")
async def teams(request: Request, org: str | None = None, q: str | None = None) -> JSONResponse:
    """团队列表（只读身份库 keys v7 teams，带成员/项目/密钥计数）。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            team_cols = main._optional_columns(conn, "teams", ("models",))
            extra = ", models" if "models" in team_cols else ""
            rows = [
                dict(row)
                for row in conn.execute(
                    f"SELECT id, tenant_id, organization_id, name, team_alias, description, enabled{extra} FROM teams ORDER BY id"
                ).fetchall()
            ]
            member_counts = {
                row["team_id"]: int(row["n"] or 0)
                for row in conn.execute("SELECT team_id, COUNT(*) AS n FROM team_memberships GROUP BY team_id").fetchall()
            }
            project_counts = {
                row["team_id"]: int(row["n"] or 0)
                for row in conn.execute("SELECT team_id, COUNT(*) AS n FROM projects GROUP BY team_id").fetchall()
            }
            key_counts = {
                row["team_id"]: int(row["n"] or 0)
                for row in conn.execute(
                    "SELECT team_id, COUNT(*) AS n FROM virtual_keys WHERE team_id IS NOT NULL GROUP BY team_id"
                ).fetchall()
            }
            if not scope.get("unrestricted"):
                visible_project_counts: dict[str, int] = {}
                for row in conn.execute(
                    "SELECT p.id, p.team_id, t.organization_id "
                    "FROM projects p LEFT JOIN teams t ON t.id = p.team_id"
                ).fetchall():
                    project = dict(row)
                    if main.bindings_module.can_see_project_display(
                        scope, project["id"], project.get("organization_id")
                    ):
                        visible_project_counts[project["team_id"]] = (
                            visible_project_counts.get(project["team_id"], 0) + 1
                        )
                project_counts = visible_project_counts
                key_counts = _visible_key_counts(main, scope, conn, "team_id")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    needle = q.strip().lower() if q else ""
    out = []
    for row in rows:
        if org and row["organization_id"] != org:
            continue
        if needle and needle not in " ".join(str(row.get(k) or "") for k in ("id", "name", "team_alias")).lower():
            continue
        if not _team_visibility_ok(scope, row["organization_id"]):
            continue
        row["enabled"] = bool(row["enabled"])
        if "models" in row:
            row["models"] = _normalize_allowed_models(row["models"])
        row["member_count"] = member_counts.get(row["id"], 0)
        row["project_count"] = project_counts.get(row["id"], 0)
        row["key_count"] = key_counts.get(row["id"], 0)
        out.append(row)
    return JSONResponse({"sampled_at": main._now_iso(), "teams": out})


@router.get("/api/teams/{team_id}")
async def team_detail(request: Request, team_id: str) -> JSONResponse:
    """团队详情：基础信息、成员（含用户展示名）、项目、团队密钥。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            team_cols = main._optional_columns(conn, "teams", ("models",))
            extra = ", models" if "models" in team_cols else ""
            team_row = conn.execute(
                f"SELECT id, tenant_id, organization_id, name, team_alias, description, enabled{extra} FROM teams WHERE id = ?",
                (team_id,),
            ).fetchone()
            if team_row is None:
                return JSONResponse({"error": "team_not_found"}, status_code=404)
            team = dict(team_row)
            members = [
                dict(row)
                for row in conn.execute(
                    "SELECT tm.user_id, tm.role, tm.enabled, u.login_name, u.display_name "
                    "FROM team_memberships tm LEFT JOIN users u ON u.id = tm.user_id "
                    "WHERE tm.team_id = ? ORDER BY tm.user_id",
                    (team_id,),
                ).fetchall()
            ]
            projects = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, tenant_id, team_id, project_alias, name, description, enabled FROM projects WHERE team_id = ? ORDER BY id",
                    (team_id,),
                ).fetchall()
            ]
            keys = [
                dict(row)
                for row in conn.execute(
                    "SELECT k.id, COALESCE(k.user_id, k.agent_id, k.team_id, '') AS subject_id, "
                    "k.enabled, k.user_id, k.organization_id, k.team_id, k.project_id, k.agent_id, "
                    "k.is_service_account, COALESCE(k.organization_id, t.organization_id) AS _org_id "
                    "FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
                    "WHERE k.team_id = ? ORDER BY k.id",
                    (team_id,),
                ).fetchall()
            ]
            attribution_teams, attribution_projects = _attribution_maps(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not _team_visibility_ok(scope, team.get("organization_id")):
        return JSONResponse({"error": "team_not_found"}, status_code=404)
    team["enabled"] = bool(team["enabled"])
    if "models" in team:
        team["models"] = _normalize_allowed_models(team["models"])
    for member in members:
        member["enabled"] = bool(member["enabled"])
    if not scope.get("unrestricted"):
        if "display_project_ids" in scope:
            display_ids = set(scope.get("display_project_ids") or [])
            projects = [project for project in projects if project["id"] in display_ids]
        elif scope.get("projects") is not None:
            allowed = set(scope.get("projects") or [])
            projects = [project for project in projects if project["id"] in allowed]
    for project in projects:
        project["enabled"] = bool(project["enabled"])
    visible_keys = []
    for key in keys:
        org_id = key.pop("_org_id", None)
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
        if scope.get("unrestricted") or _key_row_visible(
            main, scope, {**key, "org_id": org_id}
        ):
            _mask_key_attribution(main, scope, key, attribution_teams, attribution_projects)
            visible_keys.append(key)
    keys = visible_keys
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "team": team,
            "members": members,
            "projects": projects,
            "keys": keys,
            "timeline": _identity_timeline(
                main, ctx, [team_id], usage_column="team_id"
            ),
        }
    )


@router.get("/api/agents")
async def agents(request: Request, q: str | None = None) -> JSONResponse:
    """Agent 列表（只读身份库 keys v7 agents + 名下密钥计数）。

    Agent 是租户级实体，没有组织归属列；只有不受组织范围限制的角色能看到列表。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    if not scope.get("unrestricted"):
        return JSONResponse({"sampled_at": main._now_iso(), "agents": []})
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, tenant_id, name, enabled, kill_switch FROM agents ORDER BY id"
                ).fetchall()
            ]
            key_counts = {
                row["agent_id"]: (int(row["n"] or 0), int(row["enabled_n"] or 0))
                for row in conn.execute(
                    "SELECT agent_id, COUNT(*) AS n, SUM(CASE WHEN enabled != 0 THEN 1 ELSE 0 END) AS enabled_n "
                    "FROM virtual_keys WHERE agent_id IS NOT NULL GROUP BY agent_id"
                ).fetchall()
            }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    needle = q.strip().lower() if q else ""
    out = []
    for row in rows:
        if needle and needle not in " ".join(str(row.get(k) or "") for k in ("id", "name")).lower():
            continue
        row["enabled"] = bool(row["enabled"])
        row["kill_switch"] = bool(row["kill_switch"])
        total, enabled_total = key_counts.get(row["id"], (0, 0))
        row["key_count"] = total
        row["enabled_key_count"] = enabled_total
        out.append(row)
    return JSONResponse({"sampled_at": main._now_iso(), "agents": out})


@router.get("/api/agents/{agent_id}")
async def agent_detail(request: Request, agent_id: str) -> JSONResponse:
    """Agent 详情：基础信息、名下密钥（脱敏）与活动时间线。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    if not scope.get("unrestricted"):
        return JSONResponse({"error": "agent_not_found"}, status_code=404)
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            row = conn.execute(
                "SELECT id, tenant_id, name, enabled, kill_switch FROM agents WHERE id = ?",
                (agent_id,),
            ).fetchone()
            if row is None:
                return JSONResponse({"error": "agent_not_found"}, status_code=404)
            agent = dict(row)
            keys = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, COALESCE(user_id, agent_id, team_id, '') AS subject_id, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account FROM virtual_keys WHERE agent_id = ? ORDER BY id",
                    (agent_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    agent["enabled"] = bool(agent["enabled"])
    agent["kill_switch"] = bool(agent["kill_switch"])
    for key in keys:
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
    from server.system import catalog_governance as catalog_governance

    usage = catalog_governance._scope_usage(
        main.USAGE_DB, main.ADMIN_DB, "agent", agent_id, "month",
        registry_db=main.REGISTRY_DB,
    )
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "agent": agent,
            "keys": keys,
            "usage": usage,
            "timeline": _identity_timeline(
                main, ctx, [agent_id], usage_column="agent_id"
            ),
        }
    )


@router.get("/api/projects")
async def projects(request: Request, team: str | None = None, q: str | None = None) -> JSONResponse:
    """项目列表（只读身份库 keys v7 projects，带所属团队名与密钥计数）。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            project_cols = main._optional_columns(conn, "projects", ("models",))
            extra = "p.models, " if "models" in project_cols else ""
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT p.id, p.tenant_id, p.team_id, p.project_alias, p.name, p.description, p.enabled, "
                    f"{extra}t.name AS team_name, t.organization_id AS organization_id "
                    "FROM projects p LEFT JOIN teams t ON t.id = p.team_id ORDER BY p.id"
                ).fetchall()
            ]
            key_counts = _visible_key_counts(main, scope, conn, "project_id")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    needle = q.strip().lower() if q else ""
    out = []
    for row in rows:
        if team and row["team_id"] != team:
            continue
        if needle and needle not in " ".join(str(row.get(k) or "") for k in ("id", "name", "project_alias")).lower():
            continue
        if not main.bindings_module.can_see_project_display(
            scope, row["id"], row.get("organization_id")
        ):
            continue
        row["enabled"] = bool(row["enabled"])
        if "models" in row:
            row["models"] = _normalize_allowed_models(row["models"])
        row["key_count"] = key_counts.get(row["id"], 0)
        out.append(row)
    return JSONResponse({"sampled_at": main._now_iso(), "projects": out})


@router.get("/api/projects/{project_id}")
async def project_detail(request: Request, project_id: str) -> JSONResponse:
    """项目详情：基础信息（含团队/组织）与项目下密钥。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if (resp := _keys_store_guard(main)) is not None:
        return resp
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            project_cols = main._optional_columns(conn, "projects", ("models",))
            extra = "p.models, " if "models" in project_cols else ""
            row = conn.execute(
                "SELECT p.id, p.tenant_id, p.team_id, p.project_alias, p.name, p.description, p.enabled, "
                f"{extra}t.name AS team_name, t.organization_id AS organization_id "
                "FROM projects p LEFT JOIN teams t ON t.id = p.team_id WHERE p.id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                return JSONResponse({"error": "project_not_found"}, status_code=404)
            project = dict(row)
            keys = [
                dict(row)
                for row in conn.execute(
                    "SELECT k.id, COALESCE(k.user_id, k.agent_id, k.team_id, '') AS subject_id, "
                    "k.enabled, k.user_id, k.organization_id, k.team_id, k.project_id, k.agent_id, "
                    "k.is_service_account, COALESCE(k.organization_id, t.organization_id) AS _org_id "
                    "FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
                    "WHERE k.project_id = ? ORDER BY k.id",
                    (project_id,),
                ).fetchall()
            ]
            attribution_teams, attribution_projects = _attribution_maps(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not main.bindings_module.can_see_project_display(
        scope, project_id, project.get("organization_id")
    ):
        return JSONResponse({"error": "project_not_found"}, status_code=404)
    project["enabled"] = bool(project["enabled"])
    if "models" in project:
        project["models"] = _normalize_allowed_models(project["models"])
    visible_keys = []
    for key in keys:
        org_id = key.pop("_org_id", None)
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
        if scope.get("unrestricted"):
            visible_keys.append(key)
            continue
        visible_row = {**key, "org_id": org_id}
        if _key_row_visible(main, scope, visible_row):
            _mask_key_attribution(main, scope, key, attribution_teams, attribution_projects)
            visible_keys.append(key)
    keys = visible_keys
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "project": project,
            "keys": keys,
            "timeline": _identity_timeline(
                main, ctx, [project_id], usage_column="project_id"
            ),
        }
    )
