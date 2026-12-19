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


def _load_key_status_maps(main, conn) -> dict | None:
    """keys v7 各表启用状态映射；缺表/缺列时返回 None（退回旧状态推导）。"""
    required = {
        "users": ("id", "tenant_id", "kind", "login_name", "display_name", "enabled", "status"),
        "organization_memberships": ("user_id", "organization_id", "user_role", "enabled"),
        "teams": ("id", "tenant_id", "organization_id", "name", "team_alias", "description", "enabled"),
        "team_memberships": ("team_id", "user_id", "role", "enabled"),
        "projects": ("id", "tenant_id", "team_id", "project_alias", "name", "description", "enabled"),
        "agents": ("id", "tenant_id", "enabled", "kill_switch"),
        "organizations": ("id", "tenant_id", "kind", "enabled"),
    }
    for table, columns in required.items():
        present = set(main._optional_columns(conn, table, columns))
        if not set(columns).issubset(present):
            return None
    try:
        users = {
            row["id"]: {"enabled": bool(row["enabled"]), "status": row["status"]}
            for row in conn.execute("SELECT id, enabled, status FROM users").fetchall()
        }
        teams = {
            row["id"]: {"organization_id": row["organization_id"], "enabled": bool(row["enabled"])}
            for row in conn.execute("SELECT id, organization_id, enabled FROM teams").fetchall()
        }
        projects = {
            row["id"]: {"team_id": row["team_id"], "enabled": bool(row["enabled"])}
            for row in conn.execute("SELECT id, team_id, enabled FROM projects").fetchall()
        }
        agents = {
            row["id"]: {"enabled": bool(row["enabled"]), "kill_switch": bool(row["kill_switch"])}
            for row in conn.execute("SELECT id, enabled, kill_switch FROM agents").fetchall()
        }
        organizations = {
            row["id"]: bool(row["enabled"])
            for row in conn.execute("SELECT id, enabled FROM organizations").fetchall()
        }
        org_memberships = {
            (row["user_id"], row["organization_id"]): bool(row["enabled"])
            for row in conn.execute("SELECT user_id, organization_id, enabled FROM organization_memberships").fetchall()
        }
        team_memberships = {
            (row["team_id"], row["user_id"]): bool(row["enabled"])
            for row in conn.execute("SELECT team_id, user_id, enabled FROM team_memberships").fetchall()
        }
    except sqlite3.Error:
        return None
    return {
        "users": users,
        "teams": teams,
        "projects": projects,
        "agents": agents,
        "organizations": organizations,
        "org_memberships": org_memberships,
        "team_memberships": team_memberships,
    }


def _new_model_key_status(main, row: dict, maps: dict, now_unix: int) -> str:
    """keys v7 新模型的密钥状态：顺序对齐数据面校验（已吊销→到期→归属与启用）。"""
    if not row["enabled"]:
        return "revoked"
    if row.get("expires_at") is not None:
        expires_unix = main._rfc3339_unix(row["expires_at"])
        if expires_unix is None:
            return "expiry_invalid"
        if now_unix >= expires_unix:
            return "expired"
    user_id = row.get("user_id")
    team_id = row.get("team_id")
    project_id = row.get("project_id")
    agent_id = row.get("agent_id")
    org_id = row.get("organization_id")
    is_sa = bool(row.get("is_service_account"))
    if is_sa and (user_id or not team_id):
        return "service_account_invalid"
    if not user_id and not team_id and not agent_id:
        return "key_owner_missing"
    if user_id:
        user = maps["users"].get(user_id)
        if user is None:
            return "user_missing"
        if not user["enabled"] or user["status"] == "disabled":
            return "user_disabled"
    team = maps["teams"].get(team_id) if team_id else None
    if team_id:
        if team is None:
            return "team_missing"
        if not team["enabled"]:
            return "team_disabled"
    if project_id:
        project = maps["projects"].get(project_id)
        if project is None:
            return "project_missing"
        if not project["enabled"]:
            return "project_disabled"
        if not team_id or project["team_id"] != team_id:
            return "project_team_mismatch"
    if agent_id:
        agent = maps["agents"].get(agent_id)
        if agent is None:
            return "agent_missing"
        if not agent["enabled"] or agent["kill_switch"]:
            return "agent_disabled"
    team_org = team["organization_id"] if team else None
    if org_id and team_org and org_id != team_org:
        return "organization_team_mismatch"
    effective_org = org_id or team_org
    if not effective_org or effective_org not in maps["organizations"]:
        return "org_missing"
    if user_id:
        if (user_id, effective_org) not in maps["org_memberships"]:
            return "org_member_missing"
        if not maps["org_memberships"][(user_id, effective_org)]:
            return "org_member_disabled"
        if team_id:
            if (team_id, user_id) not in maps["team_memberships"]:
                return "team_member_missing"
            if not maps["team_memberships"][(team_id, user_id)]:
                return "team_member_disabled"
    if not maps["organizations"][effective_org]:
        return "org_disabled"
    return "active"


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
    有这一列才带键，没有就不带。支持按归属/类型筛选：`type` = personal / team / service_account / agent。
    状态在读取时推导，顺序和网关的判定一致：已吊销 → 已过期 → 主体 → 组织。
    近况（最后使用时间、本月用量）从用量库算，算不出来就在 usage 里写明原因，密钥列表本身照常。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse({"error": "keys_store_not_configured"}, status_code=503)
    sa_filter: bool | None = None
    if service_account not in (None, ""):
        lowered = service_account.strip().lower()
        if lowered in ("true", "1"):
            sa_filter = True
        elif lowered in ("false", "0"):
            sa_filter = False
        else:
            return JSONResponse(
                {"error": "invalid_parameters", "detail": "service_account 只能是 true / false"},
                status_code=422,
            )
    if key_type not in (None, "") and key_type not in (
        "personal", "team", "service_account", "agent"
    ):
        return JSONResponse(
            {
                "error": "invalid_parameters",
                "detail": "type 只能是 personal / team / service_account / agent",
            },
            status_code=422,
        )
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
            key_columns_present = main._optional_columns(conn, "virtual_keys", main._KEY_OPTIONAL_COLUMNS)
            key_columns = main._select_columns("k", key_columns_present)
            subject_name = ", s.name AS subject_name" if main._optional_columns(conn, "subjects", ("name",)) else ""
            org_name = ", o.name AS org_name" if main._optional_columns(conn, "organizations", ("name",)) else ""
            rows = [
                dict(r)
                for r in conn.execute(
                    sql.format(subject_name=subject_name, org_name=org_name, key_columns=key_columns)
                ).fetchall()
            ]
            has_ownership = "is_service_account" in key_columns_present
            status_maps = _load_key_status_maps(main, conn) if has_ownership else None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    for r in rows:
        if "is_service_account" in r:
            r["is_service_account"] = bool(r["is_service_account"])
    if not scope.get("unrestricted"):
        rows = [
            r for r in rows
            if main.bindings_module.can_see_org(scope, r.get("organization_id") or r.get("org_id"))
            and main.bindings_module.can_see_project(
                scope, r.get("project_id") or r.get("default_project_id")
            )
        ]
    def _key_matches(r: dict) -> bool:
        if user and r.get("user_id") != user:
            return False
        if team and r.get("team_id") != team:
            return False
        if org and r.get("organization_id") != org:
            return False
        if project and r.get("project_id") != project:
            return False
        if agent and r.get("agent_id") != agent:
            return False
        if sa_filter is not None and bool(r.get("is_service_account", False)) != sa_filter:
            return False
        if key_type not in (None, ""):
            is_sa = bool(r.get("is_service_account", False))
            if key_type == "service_account" and not is_sa:
                return False
            if key_type == "personal" and not (
                r.get("user_id") and not r.get("team_id") and not r.get("agent_id")
            ):
                return False
            if key_type == "team" and not (r.get("team_id") and not r.get("user_id") and not is_sa):
                return False
            if key_type == "agent" and not r.get("agent_id"):
                return False
        return True
    rows = [r for r in rows if _key_matches(r)]
    now = datetime.now(timezone.utc)
    for r in rows:
        r["enabled"] = bool(r["enabled"])
        r["subject_enabled"] = None if r["subject_enabled"] is None else bool(r["subject_enabled"])
        r["org_enabled"] = None if r["org_enabled"] is None else bool(r["org_enabled"])
        if has_ownership and status_maps is not None:
            r["status"] = _new_model_key_status(main, r, status_maps, int(now.timestamp()))
        else:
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


# ─── keys v7 新身份模型：用户 / 团队 / 项目只读路由 ────────────────────────────

_IDENTITY_TABLES = {
    "users": ("id", "tenant_id", "kind", "login_name", "display_name", "enabled", "status"),
    "organization_memberships": ("user_id", "organization_id", "user_role", "enabled"),
    "teams": ("id", "tenant_id", "organization_id", "name", "team_alias", "description", "enabled"),
    "team_memberships": ("team_id", "user_id", "role", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "project_alias", "name", "description", "enabled"),
}
_KEY_OWNERSHIP_COLUMNS = ("user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account")


def _missing_identity_model(main, conn) -> list[str]:
    missing: list[str] = []
    for table, columns in _IDENTITY_TABLES.items():
        present = set(main._optional_columns(conn, table, columns))
        if not set(columns).issubset(present):
            missing.append(table)
    key_cols = set(main._optional_columns(conn, "virtual_keys", _KEY_OWNERSHIP_COLUMNS))
    if not set(_KEY_OWNERSHIP_COLUMNS).issubset(key_cols):
        missing.append("virtual_keys(新归属列)")
    return missing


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


def _project_visibility_ok(scope, project_id: str, organization_id: str | None) -> bool:
    from server.auth import bindings as bindings_module

    if scope.get("unrestricted"):
        return True
    return bindings_module.can_see_org(scope, organization_id) and bindings_module.can_see_project(
        scope, project_id
    )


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
    try:
        conn = _connect_keys(main)
        try:
            if (resp := _identity_model_ready(main, conn)) is not None:
                return resp
            raw_users, memberships, team_members, key_counts = _load_user_bundle(main, conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    needle = q.strip().lower() if q else ""
    rows = []
    for user in raw_users:
        orgs = memberships.get(user["id"], [])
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
        if not _user_visibility_ok(scope, [m["organization_id"] for m in orgs]):
            continue
        rows.append(_user_payload(user, orgs, teams, key_counts.get(user["id"], {})))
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
            keys = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, subject_id, enabled, organization_id, team_id, project_id, agent_id, is_service_account FROM virtual_keys WHERE user_id = ? ORDER BY id",
                    (user_id,),
                ).fetchall()
            ]
            org_names = {
                row["id"]: row["name"]
                for row in conn.execute("SELECT id, name FROM organizations").fetchall()
            } if "name" in main._optional_columns(conn, "organizations", ("name",)) else {}
            team_names = {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM teams").fetchall()}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    user = next((u for u in raw_users if u["id"] == user_id), None)
    orgs = memberships.get(user_id, [])
    if user is None or not _user_visibility_ok(scope, [m["organization_id"] for m in orgs]):
        return JSONResponse({"error": "user_not_found"}, status_code=404)
    for org in orgs:
        org["organization_name"] = org_names.get(org["organization_id"])
    teams = team_members.get(user_id, [])
    for team in teams:
        team["team_name"] = team_names.get(team["team_id"])
    for key in keys:
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "user": _user_payload(user, orgs, teams, key_counts.get(user_id, {})),
            "organizations": orgs,
            "teams": teams,
            "keys": keys,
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
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, tenant_id, organization_id, name, team_alias, description, enabled FROM teams ORDER BY id"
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
            team_row = conn.execute(
                "SELECT id, tenant_id, organization_id, name, team_alias, description, enabled FROM teams WHERE id = ?",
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
                    "SELECT id, subject_id, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account FROM virtual_keys WHERE team_id = ? ORDER BY id",
                    (team_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not _team_visibility_ok(scope, team.get("organization_id")):
        return JSONResponse({"error": "team_not_found"}, status_code=404)
    team["enabled"] = bool(team["enabled"])
    for member in members:
        member["enabled"] = bool(member["enabled"])
    for project in projects:
        project["enabled"] = bool(project["enabled"])
    for key in keys:
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "team": team,
            "members": members,
            "projects": projects,
            "keys": keys,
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
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT p.id, p.tenant_id, p.team_id, p.project_alias, p.name, p.description, p.enabled, "
                    "t.name AS team_name, t.organization_id AS organization_id "
                    "FROM projects p LEFT JOIN teams t ON t.id = p.team_id ORDER BY p.id"
                ).fetchall()
            ]
            key_counts = {
                row["project_id"]: int(row["n"] or 0)
                for row in conn.execute(
                    "SELECT project_id, COUNT(*) AS n FROM virtual_keys WHERE project_id IS NOT NULL GROUP BY project_id"
                ).fetchall()
            }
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
        if not _project_visibility_ok(scope, row["id"], row.get("organization_id")):
            continue
        row["enabled"] = bool(row["enabled"])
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
            row = conn.execute(
                "SELECT p.id, p.tenant_id, p.team_id, p.project_alias, p.name, p.description, p.enabled, "
                "t.name AS team_name, t.organization_id AS organization_id "
                "FROM projects p LEFT JOIN teams t ON t.id = p.team_id WHERE p.id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                return JSONResponse({"error": "project_not_found"}, status_code=404)
            project = dict(row)
            keys = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, subject_id, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account FROM virtual_keys WHERE project_id = ? ORDER BY id",
                    (project_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "keys_unreadable", "detail": str(exc)}, status_code=503)

    if not _project_visibility_ok(scope, project_id, project.get("organization_id")):
        return JSONResponse({"error": "project_not_found"}, status_code=404)
    project["enabled"] = bool(project["enabled"])
    for key in keys:
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "project": project,
            "keys": keys,
        }
    )
