"""团队只读查询共享逻辑：页面 /api/teams* 与对话 list_teams / team_detail 共用。

- 调用方显式传入数据范围 scope；可见团队按 can_see_org，无范围/无效范围零可见。
- 受限角色计数与内嵌项目/密钥沿用 #143 的 display_project_ids /
  can_see_project_display / key_row_visible 口径，不另写第二套裁剪。
- 成员花费与预算余量批量读取（成员关系、成员预算策略、按周期分组用量各一次），
  不随成员数线性增长；花费口径与 _scope_usage / estimate_cost_micros 一致，
  预算投影与 read_quotas 同一计算。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from server.pricing.lookup import load_registry_usage_context, resolve_usage_provider
from server.system import catalog_governance
from server.usage.key_query import (
    _normalize_allowed_models,
    attach_key_status,
    attribution_maps,
    key_row_visible,
    mask_key_attribution,
    missing_identity_model,
    status_optional_select,
)
from server.usage.summary import reporting_offset_minutes


class TeamQueryError(Exception):
    """团队共享只读查询的可读错误：code 给页面/工具分支，detail 给人看。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def _open_keys(main):
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        raise TeamQueryError("keys_store_not_configured")
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        raise TeamQueryError("keys_unreadable", str(exc)) from exc


def _identity_model_error(main, conn) -> TeamQueryError | None:
    missing = missing_identity_model(main, conn)
    if not missing:
        return None
    return TeamQueryError(
        "identity_model_not_ready",
        "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐",
    )


_KEY_COUNT_GROUPS = {
    "project_id": "k.project_id",
    "team_id": "k.team_id",
}


def default_project_column(main, conn) -> str:
    """#98 默认归属列老库可能没有：有列才选，供 key_row_visible 回退口径使用。"""
    if "default_project_id" in main._optional_columns(conn, "virtual_keys", ("default_project_id",)):
        return ", k.default_project_id"
    return ""


def visible_key_counts(main, scope, conn, column: str) -> dict[str, int]:
    """按项目 / 团队统计当前范围可见的密钥数。

    不受限角色数全部引用；受限角色用密钥列表同一 key_row_visible 口径逐把判定，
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
        f"{default_project_column(main, conn)} {base}"
    ).fetchall():
        key_row = dict(row)
        if key_row_visible(main, scope, key_row):
            counts[key_row["key_group"]] = counts.get(key_row["key_group"], 0) + 1
    return counts


def _organization_names(main, conn) -> dict[str, str | None]:
    """组织可读名：旧库缺 organizations.name 列返回空映射，空名称按 null 处理。"""
    if "name" not in main._optional_columns(conn, "organizations", ("name",)):
        return {}
    return {
        str(row["id"]): (str(row["name"]) if row["name"] else None)
        for row in conn.execute("SELECT id, name FROM organizations").fetchall()
    }


def list_teams(
    main,
    scope: dict[str, Any] | None,
    *,
    org: str | None = None,
    q: str | None = None,
    member: str | None = None,
) -> list[dict[str, Any]]:
    """团队目录：可见团队、成员筛选（含停用成员关系）、组织可读名与可见计数。"""
    if not isinstance(scope, dict):
        scope = {"invalid": True}
    try:
        conn = _open_keys(main)
        try:
            if (err := _identity_model_error(main, conn)) is not None:
                raise err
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
                key_counts = visible_key_counts(main, scope, conn, "team_id")
            org_names = _organization_names(main, conn)
            wanted_member = str(member or "").strip()
            member_team_ids: set[str] = set()
            if wanted_member:
                member_team_ids = {
                    str(row["team_id"])
                    for row in conn.execute(
                        "SELECT DISTINCT team_id FROM team_memberships WHERE user_id = ?",
                        (wanted_member,),
                    ).fetchall()
                }
        finally:
            conn.close()
    except TeamQueryError:
        raise
    except sqlite3.Error as exc:
        raise TeamQueryError("keys_unreadable", str(exc)) from exc

    wanted_org = str(org or "").strip()
    needle = str(q or "").strip().lower()
    out: list[dict[str, Any]] = []
    for row in rows:
        if wanted_org and row.get("organization_id") != wanted_org:
            continue
        if wanted_member and row["id"] not in member_team_ids:
            continue
        if needle and needle not in " ".join(
            str(row.get(key) or "") for key in ("id", "name", "team_alias")
        ).lower():
            continue
        if not main.bindings_module.can_see_org(scope, row.get("organization_id")):
            continue
        org_id = row.get("organization_id")
        item: dict[str, Any] = {
            "id": row["id"],
            "tenant_id": row.get("tenant_id"),
            "organization_id": org_id,
            "organization_name": org_names.get(org_id) if org_id else None,
            "name": row.get("name"),
            "team_alias": row.get("team_alias"),
            "description": row.get("description"),
            "enabled": bool(row.get("enabled")),
            "member_count": member_counts.get(row["id"], 0),
            "project_count": project_counts.get(row["id"], 0),
            "key_count": key_counts.get(row["id"], 0),
        }
        if "models" in row:
            item["models"] = _normalize_allowed_models(row.get("models"))
        out.append(item)
    return out


def _budget_projection(policy: dict[str, Any], usage: dict[str, Any] | None, period: str) -> dict[str, Any]:
    """成员预算投影：与 read_quotas 同一 used_percent / remaining / over_by 计算。"""
    if usage is None:
        return {
            "period": period,
            "max_requests": policy.get("max_requests"),
            "max_tokens": policy.get("max_tokens"),
            "max_amount_micros": policy.get("max_amount_micros"),
            "usage": None,
            "used_percent": None,
            "remaining": None,
            "over_by": None,
        }
    usage_out = {
        "requests": int(usage["requests"]),
        "tokens": int(usage["tokens"]),
        "spent_micros": int(usage["spent_micros"]),
        "unpriced_tokens": int(usage["unpriced_tokens"]),
    }
    ratios = []
    for limit_key, usage_key in (
        ("max_requests", "requests"),
        ("max_tokens", "tokens"),
        ("max_amount_micros", "spent_micros"),
    ):
        limit = policy.get(limit_key)
        if isinstance(limit, int) and limit > 0:
            ratios.append(round(100.0 * usage_out[usage_key] / limit, 2))
    used_percent = max(ratios) if ratios else None
    remaining: dict[str, Any] = {}
    over_by: dict[str, int] = {}
    for limit_key, usage_key, name in (
        ("max_requests", "requests", "requests"),
        ("max_tokens", "tokens", "tokens"),
        ("max_amount_micros", "spent_micros", "spent_micros"),
    ):
        limit = policy.get(limit_key)
        used = int(usage_out[usage_key])
        if isinstance(limit, int) and limit >= 0:
            remaining[name] = limit - used
            over_by[name] = max(used - limit, 0)
        else:
            remaining[name] = None
            over_by[name] = 0
    return {
        "period": period,
        "max_requests": policy.get("max_requests"),
        "max_tokens": policy.get("max_tokens"),
        "max_amount_micros": policy.get("max_amount_micros"),
        "usage": usage_out,
        "used_percent": used_percent,
        "remaining": remaining,
        "over_by": over_by,
    }


def _load_member_policies(main, team_id: str) -> tuple[str, dict[str, dict[str, Any]]]:
    """读本团队的 team_member 预算策略；登记库不可读/缺配额表按 unavailable。"""
    db = main.REGISTRY_DB
    if not db or not Path(db).exists():
        return "unavailable", {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return "unavailable", {}
    try:
        if not catalog_governance._table_exists(conn, "quota_policies"):
            return "unavailable", {}
        rows = conn.execute(
            "SELECT * FROM quota_policies WHERE scope_kind = 'team_member'"
        ).fetchall()
    except sqlite3.Error:
        return "unavailable", {}
    finally:
        conn.close()
    prefix = team_id + ":"
    policies: dict[str, dict[str, Any]] = {}
    for row in rows:
        scope_id = str(row["scope_id"] or "")
        if scope_id.startswith(prefix):
            user_id = scope_id[len(prefix):]
            if user_id:
                policies[user_id] = dict(row)
    return "ok", policies


def _load_member_usage(
    main,
    team_id: str,
    user_periods: dict[str, str],
    offset_minutes: int,
) -> tuple[str, dict[tuple[str, str], dict[str, int]]]:
    """按周期批量聚合本团队成员的 usage_daily；查询次数只随不同周期数变化。"""
    result: dict[tuple[str, str], dict[str, int]] = {
        (user_id, period): {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}
        for user_id, period in user_periods.items()
    }
    periods = sorted(set(user_periods.values()))
    if not periods:
        return "ok", result
    db = main.USAGE_DB
    if not db or not Path(db).exists():
        return "unavailable", {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return "unavailable", {}
    try:
        if not catalog_governance._table_exists(conn, "usage_daily"):
            return "unavailable", {}
        present = {info[1] for info in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        required = {"team_id", "user_id", "day", "model", "calls", "tokens_in", "tokens_out", "cached_tokens"}
        if not required.issubset(present):
            return "unavailable", {}
        ep_expr = "endpoint_id" if "endpoint_id" in present else "''"
        provider_expr = "provider" if "provider" in present else "''"
        lookup = catalog_governance._price_lookup(main.ADMIN_DB)
        endpoints, provider_ids = load_registry_usage_context(main.REGISTRY_DB)
        for period in periods:
            start, end = catalog_governance._period_bounds(period, offset_minutes)
            where = "team_id = ?"
            args: list[Any] = [team_id]
            if start and end:
                where += " AND day >= ? AND day <= ?"
                args.extend([start, end])
            rows = conn.execute(
                f"SELECT user_id, model, {ep_expr} AS endpoint_id, {provider_expr} AS provider, "
                "COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(tokens_in),0) AS ti, "
                "COALESCE(SUM(tokens_out),0) AS to_, COALESCE(SUM(cached_tokens),0) AS cached "
                f"FROM usage_daily WHERE {where} "
                f"GROUP BY user_id, model, {ep_expr}, {provider_expr}",
                args,
            ).fetchall()
            for row in rows:
                user_id = str(row["user_id"] or "")
                if user_periods.get(user_id) != period:
                    continue
                calls = int(row["calls"] or 0)
                tokens_in = int(row["ti"] or 0)
                tokens_out = int(row["to_"] or 0)
                cached = min(int(row["cached"] or 0), tokens_in)
                bucket = result[(user_id, period)]
                bucket["requests"] += calls
                bucket["tokens"] += tokens_in + tokens_out
                endpoint_id = str(row["endpoint_id"] or "")
                provider_id, native_format = resolve_usage_provider(
                    endpoints, provider_ids, endpoint_id, row["provider"]
                )
                price = lookup.resolve(
                    str(row["model"] or ""),
                    endpoint_id=endpoint_id,
                    provider_id=provider_id,
                    native_format=native_format,
                )
                if price is None:
                    bucket["unpriced_tokens"] += tokens_in + tokens_out
                    continue
                bucket["spent_micros"] += catalog_governance.estimate_cost_micros(
                    price, tokens_in, tokens_out, cached
                )
    except sqlite3.Error:
        return "unavailable", {}
    finally:
        conn.close()
    return "ok", result


def _attach_member_spend(main, team_id: str, members: list[dict[str, Any]]) -> None:
    """为成员行批量补成员花费与预算余量字段（就地修改）。"""
    if not members:
        return
    policies_state, policies = _load_member_policies(main, team_id)
    plans: list[tuple[dict[str, Any], dict[str, Any] | None, str]] = []
    user_periods: dict[str, str] = {}
    for member in members:
        user_id = str(member.get("user_id") or "")
        policy = policies.get(user_id) if policies_state == "ok" else None
        period = str((policy or {}).get("period") or "month")
        plans.append((member, policy, period))
        if user_id:
            user_periods[user_id] = period
    offset = reporting_offset_minutes(main.REGISTRY_DB)
    usage_state, usage_by_key = _load_member_usage(main, team_id, user_periods, offset)
    for member, policy, period in plans:
        user_id = str(member.get("user_id") or "")
        usage = usage_by_key.get((user_id, period)) if usage_state == "ok" else None
        spend_ok = usage is not None
        member["spend_period"] = period
        member["spend_state"] = "ok" if spend_ok else "unavailable"
        member["spend_micros"] = int(usage["spent_micros"]) if usage is not None else None
        member["unpriced_tokens"] = int(usage["unpriced_tokens"]) if usage is not None else 0
        if policies_state != "ok":
            member["budget_state"] = "unavailable"
            member["budget"] = None
        elif policy is None:
            member["budget_state"] = "unconfigured"
            member["budget"] = None
        else:
            member["budget_state"] = "configured"
            member["budget"] = _budget_projection(policy, usage if spend_ok else None, period)


def get_team_detail(main, scope: dict[str, Any] | None, team_id: str) -> dict[str, Any] | None:
    """团队详情：可见团队的基础信息、成员花费/预算、可见项目与脱敏密钥。不存在/无权限返回 None。"""
    if not isinstance(scope, dict):
        scope = {"invalid": True}
    try:
        conn = _open_keys(main)
        try:
            if (err := _identity_model_error(main, conn)) is not None:
                raise err
            team_cols = main._optional_columns(conn, "teams", ("models",))
            extra = ", models" if "models" in team_cols else ""
            team_row = conn.execute(
                f"SELECT id, tenant_id, organization_id, name, team_alias, description, enabled{extra} FROM teams WHERE id = ?",
                (team_id,),
            ).fetchone()
            if team_row is None:
                return None
            team = dict(team_row)
            if not main.bindings_module.can_see_org(scope, team.get("organization_id")):
                return None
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
                    "k.is_service_account, COALESCE(k.organization_id, t.organization_id) AS _org_id, "
                    "k.tenant_id AS _tenant_id" + status_optional_select(main, conn) +
                    " FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
                    "WHERE k.team_id = ? ORDER BY k.id",
                    (team_id,),
                ).fetchall()
            ]
            status_maps = main._load_key_status_maps(conn)
            if status_maps is None:
                missing = missing_identity_model(main, conn) or ["organizations"]
                raise TeamQueryError(
                    "identity_model_not_ready",
                    "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐",
                )
            attribution_teams, attribution_projects = attribution_maps(conn)
            org_names = _organization_names(main, conn)
        finally:
            conn.close()
    except TeamQueryError:
        raise
    except sqlite3.Error as exc:
        raise TeamQueryError("keys_unreadable", str(exc)) from exc

    team["enabled"] = bool(team["enabled"])
    if "models" in team:
        team["models"] = _normalize_allowed_models(team["models"])
    org_id = team.get("organization_id")
    team["organization_name"] = org_names.get(org_id) if org_id else None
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
    now_unix = int(datetime.now(timezone.utc).timestamp())
    visible_keys = []
    for key in keys:
        key_org_id = key.pop("_org_id", None)
        key["enabled"] = bool(key["enabled"])
        key["is_service_account"] = bool(key["is_service_account"])
        if scope.get("unrestricted") or key_row_visible(
            main, scope, {**key, "org_id": key_org_id}
        ):
            attach_key_status(main, key, status_maps, now_unix)
            mask_key_attribution(main, scope, key, attribution_teams, attribution_projects)
            visible_keys.append(key)
    _attach_member_spend(main, team_id, members)
    return {
        "team": team,
        "members": members,
        "projects": projects,
        "keys": visible_keys,
    }
