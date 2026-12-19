"""身份 / 用量读路由（从 main.py 迁出的 8 条 APIRouter 路由：密钥/组织/字典/主体/用量）。

配置与助手（KEYS_DB / USAGE_DB / usage_summary 别名 / _not_expired / _key_status /
_key_usage / _rfc3339_unix / _usage_* / _session / _unauthorized / _optional_columns /
_select_columns / _now_iso / EVENT_COLUMNS / _STATUS_CLASSES）经 server.main 动态解析。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

router = APIRouter()


def _main():
    from server import main

    return main


@router.get("/api/keys")
async def keys(request: Request) -> JSONResponse:
    """虚拟密钥（M4.2）。只读身份库；签发与吊销走变更文档的 key.create / key.revoke。

    库里只有哈希，这里永远不返回它，也没有明文可返回。四个新列（到期、前缀、创建时间、备注）与主体、组织的展示名
    都是后加的列：有这一列才带键，没有就不带。状态在读取时推导，顺序和网关的判定一致：已吊销 → 已过期 → 主体 → 组织。
    近况（最后使用时间、本月用量）从用量库算，算不出来就在 usage 里写明原因，密钥列表本身照常。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse({"error": "keys_store_not_configured"}, status_code=503)
    scope = main.bindings_module.scope_for_ctx(main, ctx)

    sql = """
        SELECT k.id, k.subject_id, k.enabled,
               k.default_project_id, k.default_application_id, k.default_tool_id,
               s.kind AS subject_kind, s.enabled AS subject_enabled, s.org_id{subject_name},
               o.kind AS org_kind, o.enabled AS org_enabled{org_name}{key_columns}
        FROM virtual_keys k
        LEFT JOIN subjects s ON s.id = k.subject_id
        LEFT JOIN organizations o ON o.id = s.org_id
        ORDER BY k.id
    """
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            # 四个新列与两个展示名都是后加的列，各自看各表的实际情况：有这一列才带键，没有就不带
            key_columns = main._select_columns("k", main._optional_columns(conn, "virtual_keys", main._KEY_OPTIONAL_COLUMNS))
            subject_name = ", s.name AS subject_name" if main._optional_columns(conn, "subjects", ("name",)) else ""
            org_name = ", o.name AS org_name" if main._optional_columns(conn, "organizations", ("name",)) else ""
            rows = [
                dict(r)
                for r in conn.execute(
                    sql.format(subject_name=subject_name, org_name=org_name, key_columns=key_columns)
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not scope.get("unrestricted"):
        rows = [
            r for r in rows
            if main.bindings_module.can_see_org(scope, r.get("org_id"))
            and main.bindings_module.can_see_project(scope, r.get("default_project_id"))
        ]
    now = datetime.now(timezone.utc)
    for r in rows:
        r["enabled"] = bool(r["enabled"])
        r["subject_enabled"] = None if r["subject_enabled"] is None else bool(r["subject_enabled"])
        r["org_enabled"] = None if r["org_enabled"] is None else bool(r["org_enabled"])
        r["status"] = main._key_status(r, int(now.timestamp()))
    # 有创建时间的按新到旧排在前头；没有的（签发功能上线前就在库里的）按编号排在后面
    rows.sort(
        key=lambda r: (
            r.get("created_at") is None,
            -(main._rfc3339_unix(r["created_at"]) or 0) if r.get("created_at") else 0,
            r["id"],
        )
    )

    usage = main._key_usage([r["id"] for r in rows], now)
    if usage.get("available"):
        last_used = usage.pop("last_used")
        monthly = usage.pop("monthly")
        for r in rows:
            r["last_used_at"] = last_used.get(r["id"])
            month = monthly.get(r["id"])
            r["month_calls"] = (month or {}).get("calls") or 0
            r["month_tokens_in"] = (month or {}).get("tokens_in") or 0
            r["month_tokens_out"] = (month or {}).get("tokens_out") or 0
    return JSONResponse({"sampled_at": main._now_iso(), "keys": rows, "usage": usage})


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
               (SELECT COUNT(*) FROM subjects s WHERE s.org_id = o.id) AS subject_count,
               (SELECT COUNT(*) FROM virtual_keys k JOIN subjects s ON s.id = k.subject_id
                 WHERE s.org_id = o.id) AS key_count,
               (SELECT COUNT(*) FROM virtual_keys k JOIN subjects s ON s.id = k.subject_id
                 WHERE s.org_id = o.id AND k.enabled = 1 AND s.enabled = 1{not_expired}) AS enabled_key_count
        FROM organizations o
        ORDER BY o.id
    """
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            # 展示名列与成本中心列是后加的：有这一列才带（null = 有列但没填），没有就不带这个键
            display = main._optional_columns(conn, "organizations", ("name", "cost_center", "contact_name", "contact_email"))
            fragment, expiry_args = main._not_expired(conn, "k", datetime.now(timezone.utc))
            rows = [
                dict(r)
                for r in conn.execute(
                    sql.format(display=main._select_columns("o", display), not_expired=" AND " + fragment),
                    expiry_args,
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not scope.get("unrestricted"):
        rows = [row for row in rows if main.bindings_module.can_see_org(scope, row.get("id"))]
    for row in rows:
        row["enabled"] = bool(row["enabled"])
    return JSONResponse({"sampled_at": main._now_iso(), "organizations": rows})


@router.get("/api/dictionary")
async def dictionary(request: Request, kind: str | None = None) -> JSONResponse:
    """归属字典（M1.4）：项目 / 应用 / 工具三类条目只读身份库；写入走 dictionary.upsert / disable。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse({"error": "keys_store_not_configured"}, status_code=503)
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    if kind is not None and kind not in ("project", "application", "tool"):
        return JSONResponse(
            {"error": "invalid_parameters", "detail": "kind 只能是 project / application / tool"},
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
            sql = "SELECT kind, id, name, enabled FROM dictionary_entries"
            params: tuple = ()
            if kind is not None:
                sql += " WHERE kind = ?"
                params = (kind,)
            rows = [dict(r) for r in conn.execute(sql + " ORDER BY kind, id", params).fetchall()]
            # 默认归属引用数：密钥表缺哪一列就不统计哪一类
            counts: dict[tuple[str, str], int] = {}
            for entry_kind, column in (
                ("project", "default_project_id"),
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
        if scope.get("invalid") or not scope.get("org_id"):
            rows = []
        elif scope.get("projects") is not None:
            allowed = set(scope["projects"])
            rows = [row for row in rows if row["kind"] == "project" and row["id"] in allowed]
    for row in rows:
        row["enabled"] = bool(row["enabled"])
        row["default_key_count"] = counts.get((str(row["kind"]), str(row["id"])), 0)
    return JSONResponse({"sampled_at": main._now_iso(), "entries": rows})


@router.get("/api/subjects")
async def subjects(request: Request) -> JSONResponse:
    """主体（归属字典的第二节）。只读身份库；写入走变更文档的 subject.upsert / subject.disable。

    两个数量在同一条查询里数出来：名下密钥总数、其中启用中的。
    「启用中」与组织页同一口径：密钥启用、主体也启用，库里有了到期列还要没过期——也就是现在能通过认证的把数。
    主体停用时它名下的密钥整体认证失败，所以是 0；恢复后会有几把回来，看停用 / 恢复确认框里的数。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse({"error": "keys_store_not_configured"}, status_code=503)
    scope = main.bindings_module.scope_for_ctx(main, ctx)

    sql = """
        SELECT s.id, s.kind, s.org_id, s.enabled{display},
               o.kind AS org_kind{org_display},
               (SELECT COUNT(*) FROM virtual_keys k WHERE k.subject_id = s.id) AS key_count,
               (SELECT COUNT(*) FROM virtual_keys k WHERE k.subject_id = s.id AND k.enabled = 1 AND s.enabled = 1{not_expired}) AS enabled_key_count
        FROM subjects s
        LEFT JOIN organizations o ON o.id = s.org_id
        ORDER BY s.id
    """
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            # 两处展示名都是后加的列，各自看各表的实际情况：有这一列才带键（null = 有列但没起名），没有就不带
            display = main._optional_columns(conn, "subjects", ("name",))
            has_org_name = bool(main._optional_columns(conn, "organizations", ("name",)))
            fragment, expiry_args = main._not_expired(conn, "k", datetime.now(timezone.utc))
            rows = [
                dict(r)
                for r in conn.execute(
                    sql.format(
                        display=main._select_columns("s", display),
                        org_display=", o.name AS org_name" if has_org_name else "",
                        not_expired=" AND " + fragment,
                    ),
                    expiry_args,
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not scope.get("unrestricted"):
        rows = [row for row in rows if main.bindings_module.can_see_org(scope, row.get("org_id"))]
    for row in rows:
        row["enabled"] = bool(row["enabled"])
    return JSONResponse({"sampled_at": main._now_iso(), "subjects": rows})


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
    customer: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    limit: str | None = None,
) -> JSONResponse:
    """按组织 / 项目 / 应用 / 密钥 / 用户 / 团队 / Agent / 客户 / 模型 / 服务商多维交叉汇总；只读 usage_daily。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    filters = {
        "org": org, "project": project, "application": application,
        "key": key, "user": user, "team": team, "agent": agent,
        "customer": customer, "model": model, "provider": provider, "status": status,
    }
    filters.update(main.bindings_module.scope_filters(scope))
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
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> JSONResponse:
    """按时间、组织、项目、主体、密钥、模型、状态码筛选用量事件，新到旧。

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

    where, args = ["1=1"], []
    if not scope.get("unrestricted"):
        if scope.get("invalid") or not scope.get("org_id"):
            where.append("1 = 0")
        else:
            where.append("org_id = ?")
            args.append(scope["org_id"])
            if scope.get("projects") is not None:
                projects = list(scope["projects"])
                if projects:
                    where.append("project_id IN (" + ",".join("?" for _ in projects) + ")")
                    args.extend(projects)
                else:
                    where.append("1 = 0")
    if start or end:
        if start:
            where.append("ts >= ?")
            args.append(start)
        if end:
            where.append("ts < ?")
            args.append(end)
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
        if status in main._STATUS_CLASSES:
            low = main._STATUS_CLASSES[status]
            where.append("status_code >= ? AND status_code < ?")
            args.extend([low, low + 100])
        elif status.isdigit():
            where.append("status_code = ?")
            args.append(int(status))
        else:
            return JSONResponse({"error": "invalid_status", "detail": "状态要是 2xx / 4xx / 5xx 或具体状态码"}, status_code=422)
    clause = " AND ".join(where)

    try:
        totals = main._usage_query(
            f"""SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END) AS failed,
                       SUM(CASE WHEN status_code >= 400 AND status_code < 500 THEN 1 ELSE 0 END) AS rejected,
                       SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out
                FROM usage_events WHERE {clause}""",
            args,
        )[0]
        rows = main._usage_query(
            f"SELECT {', '.join(main.EVENT_COLUMNS)} FROM usage_events WHERE {clause} ORDER BY ts DESC, request_id LIMIT ? OFFSET ?",
            [*args, limit, offset],
        )
    except sqlite3.Error as exc:
        return JSONResponse({"error": "usage_db_unreadable", "detail": str(exc)}, status_code=503)

    return JSONResponse({
        "sampled_at": main._now_iso(),
        "total": totals["total"] or 0,
        "failed": totals["failed"] or 0,
        "rejected": totals["rejected"] or 0,
        "tokens_in": totals["tokens_in"] or 0,
        "tokens_out": totals["tokens_out"] or 0,
        "limit": limit,
        "offset": offset,
        "rows": rows,
    })
