"""密钥展示状态与近况只读计算：按新身份模型归属判定状态与按密钥用量近况。

从 main.py 迁出；配置与用量助手经 server.main 动态解析，保持 main.REGISTRY_DB / USAGE_DB 等 patch 点。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from server.core.read_helpers import (
    _optional_columns,
    _rfc3339_unix,
)

# 密钥展示状态全集（与页面 keyStatusLabel 同口径）：对话 list_keys 的 status 筛选只接受这些值。
# 25 个状态：active 置首，其余按网关 validate_chain 判定顺序（docs/design/250-密钥筛选与状态判定对齐.md）。
KEY_STATUSES = (
    "active",
    "revoked",
    "blocked",
    "expiry_invalid",
    "expired",
    "service_account_invalid",
    "key_owner_missing",
    "team_missing",
    "project_missing",
    "project_team_mismatch",
    "agent_missing",
    "organization_team_mismatch",
    "org_missing",
    "organization_kind_invalid",
    "tenant_mismatch",
    "user_missing",
    "user_disabled",
    "org_member_missing",
    "org_member_disabled",
    "team_member_missing",
    "team_member_disabled",
    "team_disabled",
    "project_disabled",
    "agent_disabled",
    "org_disabled",
)

# 网关 OrgKind::parse 只认这两个值（大小写敏感）。
_ORG_KINDS = ("internal", "external")

# 近况查询里 IN 列表的上限：SQLite 默认一行最多 999 个绑定参数，留出余量
_KEY_USAGE_LOOKUP_MAX = 500


def _main():
    from server import main

    return main


def _not_expired(conn: sqlite3.Connection, alias: str, now: datetime) -> tuple[str, list[str]]:
    """「没过期」的 SQL 片段，给数「启用中密钥」的查询用（有了到期时间之后，启用中还得没过期）。

    到期列不在（老库）就是恒真；在的话到期时刻必须是规范写法（YYYY-MM-DDTHH:MM:SSZ）且晚于现在——
    规范写法下按字符串比和按时刻比等价。写法不规范的到期时间网关按失败关闭处理，这里同样不算启用中。
    返回 (片段, 参数)。片段里有一个占位符，调用方按它在 SQL 里出现的先后把参数拼进去。
    """
    if "expires_at" not in _optional_columns(conn, "virtual_keys", ("expires_at",)):
        return "1=1", []
    return (
        f"({alias}.expires_at IS NULL OR ({alias}.expires_at GLOB "
        "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z' "
        f"AND {alias}.expires_at > ?))",
        [now.strftime("%Y-%m-%dT%H:%M:%SZ")],
    )


def _load_key_status_maps(conn: sqlite3.Connection) -> dict | None:
    """新身份模型各表启用状态、租户、组织类型与成员关系映射；缺表/缺列时返回 None。"""
    required = {
        "users": ("id", "tenant_id", "enabled", "status"),
        "organization_memberships": ("user_id", "organization_id", "enabled"),
        "teams": ("id", "tenant_id", "organization_id", "enabled"),
        "team_memberships": ("team_id", "user_id", "enabled"),
        "projects": ("id", "tenant_id", "team_id", "enabled"),
        "agents": ("id", "tenant_id", "enabled", "kill_switch"),
        "organizations": ("id", "tenant_id", "kind", "enabled"),
    }
    for table, columns in required.items():
        present = set(_optional_columns(conn, table, columns))
        if not set(columns).issubset(present):
            return None
    try:
        users = {
            row["id"]: {
                "enabled": bool(row["enabled"]),
                "status": row["status"],
                "tenant_id": row["tenant_id"],
            }
            for row in conn.execute("SELECT id, tenant_id, enabled, status FROM users").fetchall()
        }
        teams = {
            row["id"]: {
                "organization_id": row["organization_id"],
                "enabled": bool(row["enabled"]),
                "tenant_id": row["tenant_id"],
            }
            for row in conn.execute("SELECT id, tenant_id, organization_id, enabled FROM teams").fetchall()
        }
        projects = {
            row["id"]: {
                "team_id": row["team_id"],
                "enabled": bool(row["enabled"]),
                "tenant_id": row["tenant_id"],
            }
            for row in conn.execute("SELECT id, tenant_id, team_id, enabled FROM projects").fetchall()
        }
        agents = {
            row["id"]: {
                "enabled": bool(row["enabled"]),
                "kill_switch": bool(row["kill_switch"]),
                "tenant_id": row["tenant_id"],
            }
            for row in conn.execute("SELECT id, tenant_id, enabled, kill_switch FROM agents").fetchall()
        }
        organizations = {
            row["id"]: {
                "enabled": bool(row["enabled"]),
                "kind": row["kind"],
                "tenant_id": row["tenant_id"],
            }
            for row in conn.execute("SELECT id, tenant_id, kind, enabled FROM organizations").fetchall()
        }
        org_memberships = {
            (row["user_id"], row["organization_id"]): bool(row["enabled"])
            for row in conn.execute(
                "SELECT user_id, organization_id, enabled FROM organization_memberships"
            ).fetchall()
        }
        team_memberships = {
            (row["team_id"], row["user_id"]): bool(row["enabled"])
            for row in conn.execute(
                "SELECT team_id, user_id, enabled FROM team_memberships"
            ).fetchall()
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


def _new_model_key_status(row: dict, maps: dict, now_unix: int) -> str:
    """keys v7 新模型的密钥状态：判定顺序与网关 validate_chain 逐项一致（#250）。

    归属引用为空串时按「已填」处理（与网关 optional_text 一致）；多环同时不成立取首个原因。
    row 缺 tenant_id 键时不比较租户（合成行兼容）；blocked / expires_at 缺键按未封禁 / 未设到期处理。
    """
    if not row.get("enabled"):
        return "revoked"
    if bool(row.get("blocked")):
        return "blocked"
    if row.get("expires_at") is not None:
        expires_unix = _rfc3339_unix(row["expires_at"])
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
    if is_sa and (user_id is not None or team_id is None or agent_id is not None):
        return "service_account_invalid"
    if user_id is None and team_id is None and agent_id is None:
        return "key_owner_missing"

    team = maps["teams"].get(team_id) if team_id is not None else None
    if team_id is not None and team is None:
        return "team_missing"
    project = maps["projects"].get(project_id) if project_id is not None else None
    if project_id is not None:
        if project is None:
            return "project_missing"
        if team_id is None or project["team_id"] != team_id:
            return "project_team_mismatch"
    agent = maps["agents"].get(agent_id) if agent_id is not None else None
    if agent_id is not None and agent is None:
        return "agent_missing"

    team_org = team["organization_id"] if team else None
    if org_id is not None and team_org is not None and org_id != team_org:
        return "organization_team_mismatch"
    effective_org = org_id if org_id is not None else team_org
    org = maps["organizations"].get(effective_org) if effective_org is not None else None
    if org is None:
        return "org_missing"
    if org["kind"] not in _ORG_KINDS:
        return "organization_kind_invalid"

    if "tenant_id" in row:
        key_tenant = row.get("tenant_id")
        if org["tenant_id"] != key_tenant:
            return "tenant_mismatch"
        if team is not None and team["tenant_id"] != key_tenant:
            return "tenant_mismatch"
        if project is not None and project["tenant_id"] != key_tenant:
            return "tenant_mismatch"
        user = maps["users"].get(user_id) if user_id is not None else None
        if user is not None and user["tenant_id"] != key_tenant:
            return "tenant_mismatch"
        if agent is not None and agent["tenant_id"] != key_tenant:
            return "tenant_mismatch"

    if user_id is not None:
        user = maps["users"].get(user_id)
        if user is None:
            return "user_missing"
        if not user["enabled"] or user["status"] == "disabled":
            return "user_disabled"
        org_membership = maps["org_memberships"].get((user_id, effective_org))
        if org_membership is None:
            return "org_member_missing"
        if not org_membership:
            return "org_member_disabled"
        if team_id is not None:
            team_membership = maps["team_memberships"].get((team_id, user_id))
            if team_membership is None:
                return "team_member_missing"
            if not team_membership:
                return "team_member_disabled"

    if team is not None and not team["enabled"]:
        return "team_disabled"
    if project is not None and not project["enabled"]:
        return "project_disabled"
    if agent is not None and (not agent["enabled"] or agent["kill_switch"]):
        return "agent_disabled"
    if not org["enabled"]:
        return "org_disabled"
    return "active"


def _usage_offset_minutes() -> int:
    """当前统计时区偏移（分钟）：每次读登记库 settings，改配置后无需重启管理面。"""
    main = _main()
    return main.reporting_offset_minutes(main.REGISTRY_DB)


def _key_usage(key_ids: list[str], now: datetime) -> dict:
    """每把密钥的近况：近 N 天的最后一次调用、本统计时区自然月的调用数与令牌数。

    两次带时间范围的聚合，都走时间索引，不随密钥数量增加查询次数；「本月」按统计时区的自然月算。
    用量库没接、读不了，或密钥多到查不了：available=False 并写明原因，密钥列表本身照常。
    """
    main = _main()
    offset = _usage_offset_minutes()
    reporting_now = now + timedelta(minutes=offset)
    info: dict = {
        "available": False,
        "reason": None,
        "window_days": main.IMPACT_WINDOW_DAYS,
        "month": reporting_now.strftime("%Y-%m"),
        **main.timezone_fields(offset),
    }
    if not main.USAGE_DB or not Path(main.USAGE_DB).exists():
        info["reason"] = "usage_db_not_configured"
        return info
    if not key_ids:
        info.update({"available": True, "last_used": {}, "monthly": {}})
        return info
    if len(key_ids) > _KEY_USAGE_LOOKUP_MAX:
        info["reason"] = "too_many_keys_for_usage_lookup"
        return info
    try:
        found = main.key_usage_daily(
            main.USAGE_DB,
            key_ids,
            window_days=main.IMPACT_WINDOW_DAYS,
            offset_minutes=offset,
        )
    except main.UsageSummaryError as exc:
        info["reason"] = exc.code
        return info
    info.update({"available": True, **found})
    return info
