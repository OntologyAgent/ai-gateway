"""组织目录与详情共享只读构建层（#480）。

四类读取面（页面组织目录、页面组织详情、对话 list_organizations、对话 organization_detail）
都从这里取同一口径的字段与状态：目录一次批量聚合，避免逐组织查询；配额状态复用
catalog_governance.read_org_quota_map；密钥可见计数与内嵌清单沿用 #143 共享助手
（key_row_visible / _visible_key_counts / _visible_org_key_counts / display_project_ids）。

本模块只读身份库、登记库与用量库，不写库、不返回密钥凭据与联系人（联系人由页面层按需保留）。
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from server.system import catalog_governance as catalog_governance
from server.usage import summary as usage_summary
from server.usage.key_query import (
    _normalize_allowed_models,
    attach_key_status,
    attribution_maps as _attribution_maps,
    key_row_visible as _key_row_visible,
    mask_key_attribution as _mask_key_attribution,
    missing_identity_model as _missing_identity_model,
    status_optional_select as _status_optional_select,
)

_ORG_OPTIONAL_COLUMNS = ("name", "cost_center", "contact_name", "contact_email", "models")
_DIRECTORY_TABLES = {
    "organization_memberships": ("user_id", "organization_id", "enabled"),
    "teams": ("id", "organization_id"),
}


class OrgViewError(Exception):
    """组织读取面的可读失败：页面转 503 JSON，对话工具转 ok=False。"""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail


def _authorize(main, scope, org_id: str) -> bool:
    try:
        return bool(main.bindings_module.can_see_org(scope, org_id))
    except Exception:
        return False


def _not_ready_message(missing: list[str]) -> str:
    return "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐"


def _check_directory_ready(main, conn: sqlite3.Connection) -> None:
    """目录读取所需的新身份模型表：缺表按旧库统一失败关闭（FULL 精简夹具保留可用）。"""
    missing = []
    for table, columns in _DIRECTORY_TABLES.items():
        present = set(main._optional_columns(conn, table, columns))
        if not set(columns).issubset(present):
            missing.append(table)
    if missing:
        full_missing = _missing_identity_model(main, conn) or missing
        raise OrgViewError("identity_model_not_ready", _not_ready_message(full_missing))


def _check_detail_ready(main, conn: sqlite3.Connection) -> None:
    missing = _missing_identity_model(main, conn)
    if missing:
        raise OrgViewError("identity_model_not_ready", _not_ready_message(missing))


def _connect_keys(main) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _usage_failure(exc: usage_summary.UsageSummaryError) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "reason": exc.code,
        "reason_text": catalog_governance._usage_error_text(exc.code, exc.detail),
    }


def _directory_usage(main, org_ids: list[str]) -> dict[str, Any]:
    """组织目录近 30 天调用量：一次批量按 org 汇总，缺组织按 0（无调用是有效 0）。"""
    if not org_ids:
        return {"status": "ok", "reason": None, "reason_text": None, "calls": {}}
    offset = main._usage_offset_minutes()
    start, end, _ = usage_summary.resolve_range(window_days=30, offset_minutes=offset)
    where, base_args = usage_summary._where(start, end, {})
    placeholders = ",".join("?" for _ in org_ids)

    def query(conn: sqlite3.Connection) -> dict[str, int]:
        usage_summary._check_meta(conn, offset)
        rows = conn.execute(
            f"SELECT org_id, COALESCE(SUM(calls), 0) AS calls FROM usage_daily WHERE {where} "
            f"AND org_id IN ({placeholders}) GROUP BY org_id",
            [*base_args, *org_ids],
        ).fetchall()
        return {str(row["org_id"]): int(row["calls"] or 0) for row in rows if row["org_id"]}

    try:
        calls = usage_summary._with_conn(main.USAGE_DB, query)
    except usage_summary.UsageSummaryError as exc:
        return _usage_failure(exc)
    return {"status": "ok", "reason": None, "reason_text": None, "calls": calls}


def _detail_usage(main, org_id: str) -> dict[str, Any]:
    """组织详情用量：近 30 天调用量 + 连续近 7 天逐日趋势（缺日补 0）。"""
    offset = main._usage_offset_minutes()

    def query(conn: sqlite3.Connection) -> dict[str, Any]:
        usage_summary._check_meta(conn, offset)
        start30, end30, _ = usage_summary.resolve_range(window_days=30, offset_minutes=offset)
        where30, args30 = usage_summary._where(start30, end30, {})
        row = conn.execute(
            f"SELECT COALESCE(SUM(calls), 0) AS calls FROM usage_daily WHERE {where30} AND org_id = ?",
            [*args30, org_id],
        ).fetchone()
        start7, end7, _ = usage_summary.resolve_range(window_days=7, offset_minutes=offset)
        where7, args7 = usage_summary._where(start7, end7, {})
        daily = {
            str(item["day"]): int(item["calls"] or 0)
            for item in conn.execute(
                f"SELECT day, COALESCE(SUM(calls), 0) AS calls FROM usage_daily "
                f"WHERE {where7} AND org_id = ? GROUP BY day",
                [*args7, org_id],
            ).fetchall()
        }
        cursor = date.fromisoformat(start7)
        last = date.fromisoformat(end7)
        trend = []
        while cursor <= last:
            day = cursor.isoformat()
            trend.append({"day": day, "calls": daily.get(day, 0)})
            cursor += timedelta(days=1)
        return {"calls_30d": int(row["calls"] or 0) if row is not None else 0, "trend_7d": trend}

    try:
        data = usage_summary._with_conn(main.USAGE_DB, query)
    except usage_summary.UsageSummaryError as exc:
        failure = _usage_failure(exc)
        failure["calls_30d"] = None
        failure["trend_7d"] = None
        return failure
    return {"status": "ok", "reason": None, "reason_text": None, **data}


_STATUS_KEY_COLUMNS = ("tenant_id", "enabled", "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account")


def _directory_key_counts(main, scope, conn: sqlite3.Connection):
    """目录密钥合计与启用中计数：可见密钥总数与 status == "active" 数（#250 统一口径）。

    精简/旧库夹具缺状态推导所需的身份表或归属列时（目录表本身已由 _check_directory_ready 把关），
    沿用既有兜底，不让组织目录因缺可选身份表整体不可用；受限角色仍失败关闭。
    """
    present = set(main._optional_columns(conn, "virtual_keys", _STATUS_KEY_COLUMNS))
    if set(_STATUS_KEY_COLUMNS).issubset(present) and main._load_key_status_maps(conn) is not None:
        from server.usage import routes as usage_routes

        return usage_routes._visible_org_key_counts(main, scope, conn)
    if not scope.get("unrestricted"):
        raise OrgViewError("identity_model_not_ready", _not_ready_message(_missing_identity_model(main, conn) or ["virtual_keys"]))
    cols = set(
        main._optional_columns(
            conn,
            "virtual_keys",
            ("id", "enabled", "organization_id", "team_id", "project_id", "expires_at"),
        )
    )
    if not {"enabled", "organization_id", "team_id"}.issubset(cols):
        return {}
    fragment, expiry_args = main._not_expired(conn, "k", datetime.now(timezone.utc))
    rows = conn.execute(
        "SELECT COALESCE(k.organization_id, t.organization_id) AS org_id, COUNT(*) AS n, "
        "SUM(CASE WHEN k.enabled = 1 AND o.enabled = 1 AND " + fragment + " THEN 1 ELSE 0 END) AS enabled_n "
        "FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
        "JOIN organizations o ON o.id = COALESCE(k.organization_id, t.organization_id) "
        "GROUP BY COALESCE(k.organization_id, t.organization_id)",
        expiry_args,
    ).fetchall()
    return {
        str(row["org_id"]): (int(row["n"] or 0), int(row["enabled_n"] or 0))
        for row in rows
        if row["org_id"]
    }


def build_org_directory(main, scope: dict[str, Any]) -> list[dict[str, Any]]:
    """构建组织目录（已按绑定范围裁剪）：每行带成员/密钥/团队/项目计数、用量与配额状态。"""
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        raise OrgViewError("keys_store_not_configured")
    try:
        conn = _connect_keys(main)
        try:
            _check_directory_ready(main, conn)
            optional = main._optional_columns(conn, "organizations", _ORG_OPTIONAL_COLUMNS)
            org_rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT o.id, o.kind, o.enabled"
                    + main._select_columns("o", optional)
                    + " FROM organizations o ORDER BY o.id"
                ).fetchall()
            ]
            member_counts = {
                str(row["organization_id"]): (int(row["n"] or 0), int(row["enabled_n"] or 0))
                for row in conn.execute(
                    "SELECT organization_id, COUNT(DISTINCT user_id) AS n, "
                    "COUNT(DISTINCT CASE WHEN enabled = 1 THEN user_id END) AS enabled_n "
                    "FROM organization_memberships GROUP BY organization_id"
                ).fetchall()
            }
            team_counts = {
                str(row["organization_id"]): int(row["n"] or 0)
                for row in conn.execute(
                    "SELECT organization_id, COUNT(*) AS n FROM teams WHERE organization_id IS NOT NULL "
                    "GROUP BY organization_id"
                ).fetchall()
            }
            project_rows: list[dict[str, Any]] = []
            if _table_exists(conn, "projects"):
                project_rows = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT p.id, p.team_id, t.organization_id AS organization_id "
                        "FROM projects p LEFT JOIN teams t ON t.id = p.team_id"
                    ).fetchall()
                ]
            if scope.get("unrestricted"):
                visible_orgs = org_rows
            else:
                visible_orgs = [row for row in org_rows if _authorize(main, scope, str(row.get("id")))]
            if not visible_orgs:
                return []
            visible_ids = [str(row["id"]) for row in visible_orgs]
            key_counts = _directory_key_counts(main, scope, conn)
        finally:
            conn.close()
    except OrgViewError:
        raise
    except sqlite3.Error as exc:
        raise OrgViewError("keys_unreadable", str(exc)) from exc

    projects_by_org: dict[str, int] = {}
    for project in project_rows:
        org_id = project.get("organization_id")
        if not org_id:
            continue
        if not scope.get("unrestricted") and not main.bindings_module.can_see_project_display(
            scope, project["id"], org_id
        ):
            continue
        projects_by_org[str(org_id)] = projects_by_org.get(str(org_id), 0) + 1

    usage_result = _directory_usage(main, visible_ids)
    quota_map = catalog_governance.read_org_quota_map(
        main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB, visible_ids
    )
    rows: list[dict[str, Any]] = []
    for org in visible_orgs:
        org_id = str(org["id"])
        subject_count, subjects_enabled = member_counts.get(org_id, (0, 0))
        key_count, enabled_key_count = key_counts.get(org_id, (0, 0))
        usage = {
            "status": usage_result["status"],
            "reason": usage_result["reason"],
            "reason_text": usage_result["reason_text"],
            "calls_30d": usage_result["calls"].get(org_id, 0)
            if usage_result["status"] == "ok"
            else None,
        }
        quota = quota_map.get(org_id) or {
            "status": "not_configured",
            "reason": None,
            "reason_text": None,
            "policy": None,
        }
        row = dict(org)
        if "models" in row:
            row["models"] = _normalize_allowed_models(row["models"])
        row.update(
            {
                "subject_count": subject_count,
                "subjects_enabled": subjects_enabled,
                "key_count": key_count,
                "enabled_key_count": enabled_key_count,
                "team_count": team_counts.get(org_id, 0),
                "project_count": projects_by_org.get(org_id, 0),
                "usage": usage,
                "quota": quota,
            }
        )
        rows.append(row)
    return rows


def page_directory_row(row: dict[str, Any]) -> dict[str, Any]:
    """页面组织目录行：保留既有字段名与可选列，不带 subjects_enabled。"""
    out = {
        key: row[key]
        for key in (
            "id", "kind", "name", "cost_center", "contact_name", "contact_email", "models",
        )
        if key in row
    }
    out.update(
        {
            "id": row["id"],
            "kind": row["kind"],
            "enabled": bool(row.get("enabled")),
            "subject_count": row["subject_count"],
            "key_count": row["key_count"],
            "enabled_key_count": row["enabled_key_count"],
            "team_count": row["team_count"],
            "project_count": row["project_count"],
            "usage": row["usage"],
            "quota": row["quota"],
        }
    )
    return out


def chat_directory_item(row: dict[str, Any]) -> dict[str, Any]:
    """对话组织列表行：字段名保持 subjects/keys，不含联系人。"""
    item = {
        "id": row["id"],
        "name": row.get("name"),
        "kind": row.get("kind"),
        "enabled": bool(row.get("enabled")),
        "subjects": row["subject_count"],
        "subjects_enabled": row["subjects_enabled"],
        "keys": row["key_count"],
        "keys_enabled": row["enabled_key_count"],
        "team_count": row["team_count"],
        "project_count": row["project_count"],
        "usage": row["usage"],
        "quota": row["quota"],
    }
    if "cost_center" in row:
        item["cost_center"] = row.get("cost_center")
    return item


def build_org_detail(main, scope: dict[str, Any], org_id: str) -> dict[str, Any] | None:
    """构建单个组织全貌；不存在、跨组织或无绑定统一返回 None（不泄露存在性）。"""
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        raise OrgViewError("keys_store_not_configured")
    try:
        conn = _connect_keys(main)
        try:
            _check_detail_ready(main, conn)
            optional = main._optional_columns(
                conn,
                "organizations",
                ("tenant_id", "name", "cost_center", "contact_name", "contact_email", "models"),
            )
            select_org = "SELECT id, kind, enabled" + "".join(", " + column for column in optional)
            org_row = conn.execute(select_org + " FROM organizations WHERE id = ?", (org_id,)).fetchone()
            if org_row is None:
                return None
            organization = dict(org_row)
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
            from server.usage import routes as usage_routes

            project_key_counts = usage_routes._visible_key_counts(main, scope, conn, "project_id")
            team_key_counts = usage_routes._visible_key_counts(main, scope, conn, "team_id")
            default_project = ""
            if "default_project_id" in main._optional_columns(conn, "virtual_keys", ("default_project_id",)):
                default_project = ", k.default_project_id AS _default_project_id"
            keys_sql = (
                "SELECT k.id, COALESCE(k.user_id, k.agent_id, k.team_id, '') AS subject_id, k.enabled, "
                "k.user_id, k.organization_id, k.team_id, k.project_id, k.agent_id, k.is_service_account, "
                "COALESCE(k.organization_id, t.organization_id) AS _org_id, k.tenant_id AS _tenant_id"
                + _status_optional_select(main, conn) + default_project +
                " FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
                # 唯一组织归属与目录计数同口径：有显式组织归属以显式为准，否则按所属团队的组织；
                # 跨组织挂靠密钥不再因团队归属二次计入另一个组织（#480 产品经理口径）。
                "WHERE COALESCE(k.organization_id, t.organization_id) = ? "
                "ORDER BY k.id"
            )
            key_rows = [
                dict(row)
                for row in conn.execute(keys_sql, (org_id,)).fetchall()
            ]
            status_maps = main._load_key_status_maps(conn)
            if status_maps is None:
                raise OrgViewError("identity_model_not_ready", _not_ready_message(_missing_identity_model(main, conn) or ["organizations"]))
            attribution_teams, attribution_projects = _attribution_maps(conn)
        finally:
            conn.close()
    except OrgViewError:
        raise
    except sqlite3.Error as exc:
        raise OrgViewError("keys_unreadable", str(exc)) from exc

    if not _authorize(main, scope, org_id):
        return None
    if not scope.get("unrestricted"):
        if "display_project_ids" in scope:
            display_ids: set[str] | None = set(scope.get("display_project_ids") or [])
        elif scope.get("projects") is not None:
            display_ids = set(scope.get("projects") or [])
        else:
            display_ids = None
        if display_ids is not None:
            projects = [project for project in projects if project["id"] in display_ids]

    keys: list[dict[str, Any]] = []
    enabled_key_count = 0
    now_unix = int(datetime.now(timezone.utc).timestamp())
    for row in key_rows:
        row_org = row.pop("_org_id", None)
        default_project_id = row.pop("_default_project_id", None)
        candidate = {**row, "org_id": row_org}
        if default_project_id is not None:
            candidate["default_project_id"] = default_project_id
        if not (scope.get("unrestricted") or _key_row_visible(main, scope, candidate)):
            continue
        attach_key_status(main, row, status_maps, now_unix)
        keys.append(row)
        if row["status"] == "active":
            enabled_key_count += 1

    if "enabled" in organization:
        organization["enabled"] = bool(organization["enabled"])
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
        # #143 D-3 / COO 2027-01-02 新规：受限角色清空可见范围外的团队/项目归属标识
        _mask_key_attribution(main, scope, key, attribution_teams, attribution_projects)

    summary = {
        "subject_count": len({member["user_id"] for member in members}),
        "key_count": len(keys),
        "enabled_key_count": enabled_key_count,
        "team_count": len(teams),
        "project_count": len(projects),
    }
    usage = _detail_usage(main, org_id)
    quota_map = catalog_governance.read_org_quota_map(
        main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB, [org_id]
    )
    quota = quota_map.get(org_id) or {
        "status": "not_configured",
        "reason": None,
        "reason_text": None,
        "policy": None,
    }
    return {
        "organization": organization,
        "members": members,
        "teams": teams,
        "projects": projects,
        "keys": keys,
        "summary": summary,
        "usage": usage,
        "quota": quota,
    }


def chat_organization_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """对话组织详情：去掉联系人与非公开列；旧库缺 models 列时带 models_status 说明。"""
    organization = dict(detail["organization"])
    for key in ("contact_name", "contact_email", "tenant_id"):
        organization.pop(key, None)
    if "models" not in organization:
        organization["models_status"] = (
            "身份库 organizations 表缺少 models 列（模型上限未迁移），请运行 admin migrate --keys <路径> 补齐"
        )
    from server.chat.tools import STATUS_TEXT

    keys = [
        {**key, "status_text": STATUS_TEXT.get(key.get("status"), key.get("status"))}
        for key in detail["keys"]
    ]
    return {
        "ok": True,
        "organization": organization,
        "summary": detail["summary"],
        "members": detail["members"],
        "teams": detail["teams"],
        "projects": detail["projects"],
        "keys": keys,
        "usage": detail["usage"],
        "quota": detail["quota"],
    }
