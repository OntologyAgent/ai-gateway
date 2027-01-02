"""V1.2 配置治理路由：模型组与发布矩阵（M3.2/M3.3）、配额限流（M4.5/M6）、
路由策略与选路预演（M7.2–M7.4）、被拒请求（M9.3）。

写入仍走既有变更计划（/api/change/plan → /apply → 网关二进制 admin apply）；
本模块只做只读查询、跨库校验与只读代理。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.pricing.lookup import (
    PriceLookup,
    load_registry_usage_context,
    resolve_usage_provider,
)
from server.core.timeutil import normalize_rfc3339_utc, unix_from_normalized_utc
from server.core.mcp_policy import (
    mcp_policy_payload,
    normalize_origin_entry,
    validate_credential_secret,
    validate_policy_value,
)

router = APIRouter()

DEFAULT_ROUTING_POLICY = {"failover_enabled": True, "allow_cross_provider": True, "candidate_order": []}
DEFAULT_TIMING = {"connect_timeout_ms": 5000, "headers_timeout_ms": 60000, "max_retries": 1}
DEFAULT_CIRCUIT = {
    "failure_threshold": 5,
    "open_cooldown_ms": 30000,
    "half_open_successes": 2,
    "half_open_permits": 1,
}


def _main():
    from server import main

    return main


def _ro(path: str | None) -> sqlite3.Connection | None:
    if not path or not Path(path).exists():
        return None
    try:
        conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class QueryRejected(Exception):
    """共用只读查询被拒绝或降级：路由转成 JSONResponse，对话工具转成 ok=False。"""

    def __init__(self, status_code: int, body: dict[str, Any]):
        super().__init__(str(body.get("error") or "query_rejected"))
        self.status_code = status_code
        self.body = body


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw.strip() else default
    except ValueError:
        return default
    return value


def read_registry_settings(registry_db: str | None) -> dict[str, Any]:
    """登记库 settings 里的 V1.2 运行设置（缺省用默认值），并带出设置表是否可用。"""
    result: dict[str, Any] = {
        "available": False,
        "routing": dict(DEFAULT_ROUTING_POLICY),
        "timing": dict(DEFAULT_TIMING),
        "circuit": dict(DEFAULT_CIRCUIT),
        "raw": {},
    }
    conn = _ro(registry_db)
    if conn is None:
        return result
    try:
        if not _table_exists(conn, "settings"):
            return result
        result["available"] = True
        rows = {
            str(row["key"]): str(row["value"])
            for row in conn.execute("SELECT key, value FROM settings").fetchall()
        }
        for key, target, default in (
            ("routing.policy", "routing", DEFAULT_ROUTING_POLICY),
            ("upstream.timing", "timing", DEFAULT_TIMING),
            ("circuit.policy", "circuit", DEFAULT_CIRCUIT),
        ):
            if key in rows:
                result["raw"][key] = rows[key]
                parsed = _parse_json(rows[key], None)
                if isinstance(parsed, dict):
                    result[target] = {**default, **parsed}
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return result


def routing_policy_payload(registry_db: str | None) -> dict[str, Any]:
    """路由策略只读视图：当前三项设置与候选接入点列表（页面接口与对话读工具共用）。"""
    settings = read_registry_settings(registry_db)
    endpoints = []
    conn = _ro(registry_db)
    if conn is not None:
        try:
            if _table_exists(conn, "endpoints"):
                endpoints = [
                    {
                        "id": str(row["id"]),
                        "provider_id": str(row["provider_id"]),
                        "model_name": str(row["model_name"]),
                        "native_format": str(row["native_format"]),
                        "priority": int(row["priority"]),
                        "enabled": bool(row["enabled"]),
                    }
                    for row in conn.execute(
                        "SELECT id, provider_id, model_name, native_format, priority, enabled "
                        "FROM endpoints ORDER BY model_name, priority DESC, id"
                    ).fetchall()
                ]
        except sqlite3.Error:
            endpoints = []
        finally:
            conn.close()
    return {**settings, "endpoints": endpoints}


def candidate_order_endpoint_problem(
    candidate_order: Any, registry_conn: sqlite3.Connection | None
) -> str | None:
    """候选顺序里的接入点必须都存在（表单校验与 validate_v12_ops 共用同一口径）。"""
    if registry_conn is None:
        return "登记库不可读，无法校验候选顺序"
    for endpoint_id in candidate_order:
        exists = registry_conn.execute(
            "SELECT 1 FROM endpoints WHERE id=?", (str(endpoint_id),)
        ).fetchone()
        if exists is None:
            return f"候选顺序里的接入点不存在：{endpoint_id}"
    return None


def check_candidate_order_endpoints(candidate_order: list[str], registry_db: str | None) -> str | None:
    """按登记库路径校验候选接入点存在性（供表单校验调用）。"""
    conn = _ro(registry_db)
    if conn is None:
        return "登记库不可读，无法校验候选顺序"
    try:
        if not _table_exists(conn, "endpoints"):
            return "登记库不可读，无法校验候选顺序"
        return candidate_order_endpoint_problem(candidate_order, conn)
    except sqlite3.Error:
        return "跨库校验读取失败（登记库不可读），拒绝写入。"
    finally:
        conn.close()


def read_model_groups(registry_db: str | None) -> list[dict[str, Any]]:
    """模型组属性与发布矩阵：从登记库读取；未建表返回空列表。"""
    conn = _ro(registry_db)
    if conn is None:
        return []
    try:
        groups: dict[str, dict[str, Any]] = {}
        if _table_exists(conn, "model_groups"):
            for row in conn.execute(
                "SELECT id, display_name, description, published, default_context_window, "
                "default_max_output_tokens, sort_strategy, sort_order FROM model_groups ORDER BY id"
            ).fetchall():
                groups[str(row["id"])] = {
                    "id": str(row["id"]),
                    "display_name": row["display_name"],
                    "description": row["description"],
                    "published": bool(row["published"]),
                    "default_context_window": row["default_context_window"],
                    "default_max_output_tokens": row["default_max_output_tokens"],
                    "sort_strategy": row["sort_strategy"] or "priority",
                    "sort_order": row["sort_order"],
                    "visibility_mode": "all",
                    "visible_orgs": [],
                    "configured": True,
                }
        if _table_exists(conn, "model_group_visibility"):
            for row in conn.execute(
                "SELECT model_group_id, org_id FROM model_group_visibility ORDER BY model_group_id, org_id"
            ).fetchall():
                group = groups.setdefault(
                    str(row["model_group_id"]),
                    {
                        "id": str(row["model_group_id"]),
                        "display_name": None,
                        "description": None,
                        "published": True,
                        "default_context_window": None,
                        "default_max_output_tokens": None,
                        "sort_strategy": "priority",
                        "sort_order": None,
                        "visibility_mode": "all",
                        "visible_orgs": [],
                        "configured": False,
                    },
                )
                group["visibility_mode"] = "selected"
                group["visible_orgs"].append(str(row["org_id"]))
        # 登记里实际存在的模型组也列出来（还没有属性行时标 configured=false）
        if _table_exists(conn, "endpoints"):
            for row in conn.execute(
                "SELECT model_name, COUNT(*) AS n FROM endpoints GROUP BY model_name ORDER BY model_name"
            ).fetchall():
                name = str(row["model_name"])
                group = groups.setdefault(
                    name,
                    {
                        "id": name,
                        "display_name": None,
                        "description": None,
                        "published": True,
                        "default_context_window": None,
                        "default_max_output_tokens": None,
                        "sort_strategy": "priority",
                        "sort_order": None,
                        "visibility_mode": "all",
                        "visible_orgs": [],
                        "configured": False,
                    },
                )
                group["endpoint_count"] = int(row["n"])
        # 排序口径（M3.2）：sort_order 升序（null 最后），同值按模型组名 / id 升序；
        # 该字段只决定模型组列表顺序（GET /api/model-groups 与网关 /v1/models），不参与选路候选排序。
        groups_list = sorted(groups.values(), key=_model_group_sort_key)
        for group in groups_list:
            group.setdefault("endpoint_count", 0)
        return groups_list
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _model_group_sort_key(group: dict[str, Any]) -> tuple[int, float, str]:
    """sort_order 升序、null 最后、再按 id 升序。非数值按未设置处理。"""
    raw = group.get("sort_order")
    order: float | None = None
    if isinstance(raw, bool):
        order = None
    elif isinstance(raw, (int, float)):
        order = float(raw)
    elif isinstance(raw, str):
        try:
            order = float(raw.strip())
        except ValueError:
            order = None
    return (1, 0.0, str(group.get("id") or "")) if order is None else (0, order, str(group.get("id") or ""))


def _period_bounds(period: str, offset_minutes: int = 0) -> tuple[str | None, str | None]:
    """当前统计时区（usage.day_offset）下的周期日界：day=当天、month=当月，total 无界。"""
    now = datetime.now(timezone.utc) + timedelta(minutes=offset_minutes)
    if period == "day":
        day = now.strftime("%Y-%m-%d")
        return day, day
    if period == "month":
        prefix = now.strftime("%Y-%m")
        return prefix + "-01", prefix + "-31"
    return None, None


def _period_window(
    period: str, offset_minutes: int, now: datetime | None = None
) -> tuple[datetime, datetime] | None:
    """统计时区自然日 / 自然月的 [起点, 终点)（UTC）；total 或未知周期返回 None。"""
    tz = timezone(timedelta(minutes=offset_minutes))
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local_now = current.astimezone(tz)
    if period == "day":
        start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        end_local = start_local + timedelta(days=1)
    elif period == "month":
        start_local = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start_local.month == 12:
            end_local = start_local.replace(year=start_local.year + 1, month=1)
        else:
            end_local = start_local.replace(month=start_local.month + 1)
    else:
        return None
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


_EXHAUST_DIMENSIONS = (
    ("max_requests", "requests"),
    ("max_tokens", "tokens"),
    ("max_amount_micros", "spent_micros"),
)


def expected_exhaustion(
    policy: dict[str, Any],
    usage: dict[str, Any],
    *,
    now: datetime | None = None,
    offset_minutes: int = 0,
    period: str | None = None,
) -> tuple[str | None, str | None]:
    """按当前周期已用速率估算配额预计耗尽时间（返回 (ISO UTC 时间, 维度名)）。

    口径（唯一实现，前端不自行外推）：
    - 周期窗口按统计时区 (usage.day_offset) 的自然日 / 自然月；period=total 没有时间起点，不估算。
    - 估算 = 当前时刻 + 剩余额度 / 当前周期平均速率；
      平均速率 = 当前周期已用量 / 周期已过秒数（用 usage_daily 当前周期聚合值）。
    - 只看有正上限的维度（max_requests / max_tokens / max_amount_micros）：
      None（继承）与 <=0（-1 不限、0 禁止）不参与；没有可估维度返回 null。
    - 当前周期已用 <= 0（无用量数据）不估算，避免把零速率外推；周期已过时间为 0 也不估算。
    - 按当前速度预计耗尽时间 >= 周期结束时间时，说明本周期内不会用完，返回 null。
    - 已用 >= 上限（remaining <= 0）视为已经耗尽，返回当前时刻。
    - 多个有上限维度同时存在时取最早耗尽的维度；limit_mode(soft/hard) 与 overage_action
      只影响拦截或提醒方式，不改变已用速率，不参与估算。
    """
    window = _period_window(str(period or policy.get("period") or "month"), offset_minutes, now)
    if window is None:
        return None, None
    start, end = window
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    elapsed = (current - start).total_seconds()
    period_remaining = (end - current).total_seconds()
    if elapsed <= 0 or period_remaining <= 0:
        return None, None
    best: tuple[float, str] | None = None
    for limit_key, usage_key in _EXHAUST_DIMENSIONS:
        limit = policy.get(limit_key)
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
            continue
        used = usage.get(usage_key)
        if isinstance(used, bool) or not isinstance(used, (int, float)) or used <= 0:
            continue
        remaining = limit - used
        if remaining <= 0:
            candidate = 0.0
        else:
            candidate = elapsed * remaining / used
            if candidate >= period_remaining:
                continue
        if best is None or candidate < best[0]:
            best = (candidate, usage_key)
    if best is None:
        return None, None
    seconds, dimension = best
    at = current + timedelta(seconds=seconds)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ"), dimension


def _price_lookup(admin_db: str | None, ts_unix: int | None = None) -> PriceLookup:
    """按当前时刻加载统一判价器（别名 / 接入点绑定 / 生效版本）。"""
    return PriceLookup.load(admin_db, int(time.time()) if ts_unix is None else ts_unix)


def _scope_usage(
    usage_db: str | None,
    admin_db: str | None,
    scope_kind: str,
    scope_id: str,
    period: str,
    *,
    registry_db: str | None = None,
    offset_minutes: int = 0,
) -> dict[str, int]:
    """用量库 usage_daily 里某 scope 在 period 内的请求数 / 令牌数 / 估算花费（micros）。"""
    out = {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}
    conn = _ro(usage_db)
    if conn is None:
        return out
    column = {
        "org": "org_id",
        "team": "team_id",
        "project": "project_id",
        "user": "user_id",
        "key": "virtual_key_id",
        "agent": "agent_id",
    }.get(scope_kind)
    team_member: tuple[str, str] | None = None
    if scope_kind == "team_member":
        parts = scope_id.split(":", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return out
        team_member = (parts[0], parts[1])
    elif not column:
        return out
    try:
        if not _table_exists(conn, "usage_daily"):
            return out
        start, end = _period_bounds(period, offset_minutes)
        if team_member is not None:
            where = "team_id = ? AND user_id = ?"
            args: list[Any] = [team_member[0], team_member[1]]
        else:
            where = f"{column} = ?"
            args = [scope_id]
        if start and end:
            where += " AND day >= ? AND day <= ?"
            args.extend([start, end])
        present = {info[1] for info in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        ep_expr = "endpoint_id" if "endpoint_id" in present else "''"
        provider_expr = "provider" if "provider" in present else "''"
        rows = conn.execute(
            f"SELECT model, {ep_expr} AS endpoint_id, {provider_expr} AS provider, "
            "COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(tokens_in),0) AS ti, "
            "COALESCE(SUM(tokens_out),0) AS to_, COALESCE(SUM(cached_tokens),0) AS cached "
            f"FROM usage_daily WHERE {where} GROUP BY model, {ep_expr}, {provider_expr}",
            args,
        ).fetchall()
        lookup = _price_lookup(admin_db)
        endpoints, provider_ids = load_registry_usage_context(registry_db)
        for row in rows:
            calls = int(row["calls"] or 0)
            ti = int(row["ti"] or 0)
            to_ = int(row["to_"] or 0)
            cached = min(int(row["cached"] or 0), ti)
            out["requests"] += calls
            out["tokens"] += ti + to_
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
                out["unpriced_tokens"] += ti + to_
                continue
            out["spent_micros"] += estimate_cost_micros(price, ti, to_, cached)
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def _decorate_policy(
    policy: dict[str, Any],
    usage: dict[str, int],
    period: str,
    *,
    now: datetime | None,
    offset: int,
) -> None:
    """把周期用量、百分比、余量与预计耗尽写进策略行（口径唯一实现）。"""
    policy["usage"] = usage
    ratios = []
    for limit_key, usage_key in (
        ("max_requests", "requests"),
        ("max_tokens", "tokens"),
        ("max_amount_micros", "spent_micros"),
    ):
        limit = policy.get(limit_key)
        if isinstance(limit, int) and limit > 0:
            ratios.append(round(100.0 * usage[usage_key] / limit, 2))
    policy["used_percent"] = max(ratios) if ratios else None
    remaining: dict[str, Any] = {}
    over_by: dict[str, int] = {}
    for limit_key, usage_key, name in (
        ("max_requests", "requests", "requests"),
        ("max_tokens", "tokens", "tokens"),
        ("max_amount_micros", "spent_micros", "spent_micros"),
    ):
        limit = policy.get(limit_key)
        used = int(usage[usage_key])
        if isinstance(limit, int) and limit >= 0:
            remaining[name] = limit - used
            over_by[name] = max(used - limit, 0)
        else:
            remaining[name] = None
            over_by[name] = 0
    policy["remaining"] = remaining
    policy["over_by"] = over_by
    policy["expected_exhaust_at"], policy["expected_exhaust_dimension"] = expected_exhaustion(
        policy, usage, now=now, offset_minutes=offset, period=period
    )


def read_quotas(
    registry_db: str | None,
    admin_db: str | None,
    usage_db: str | None,
    *,
    now: datetime | None = None,
    offset_minutes: int | None = None,
) -> list[dict[str, Any]]:
    """配额策略 + 当前周期用量（配额用量表按用量日汇总回填）。

    每个策略追加 expected_exhaust_at / expected_exhaust_dimension：按当前周期已用速率估算的
    预计耗尽时间（ISO UTC 或 null）。口径见 expected_exhaustion 的注释；无上限、零用量、
    无用量数据、period=total 或本周期内不会耗尽时均为 null。
    """
    conn = _ro(registry_db)
    if conn is None:
        return []
    from server.usage.summary import reporting_offset_minutes

    offset = reporting_offset_minutes(registry_db) if offset_minutes is None else int(offset_minutes)
    rows: list[dict[str, Any]] = []
    try:
        if not _table_exists(conn, "quota_policies"):
            return []
        for row in conn.execute(
            "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"
        ).fetchall():
            policy = dict(row)
            period = str(policy.get("period") or "month")
            usage = _scope_usage(
                usage_db, admin_db, str(policy["scope_kind"]), str(policy["scope_id"]),
                period,
                registry_db=registry_db,
                offset_minutes=offset,
            )
            _decorate_policy(policy, usage, period, now=now, offset=offset)
            rows.append(policy)
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return rows


def _usage_error_text(code: str, detail: str | None) -> str:
    """配额与组织视图共用的用量不可读说明（含可操作的迁移/配置提示）。"""
    if code == "usage_db_not_configured":
        return "用量库未配置或文件不存在，暂时无法计算用量；请配置 GATEWAY_USAGE_SQLITE_PATH"
    if code == "usage_summary_not_ready":
        return detail or "用量汇总表未建，请先运行 admin migrate --usage"
    if code == "usage_summary_rebuild_required":
        return detail or "统计时区已变更，日汇总正在重建或需要重试"
    if code == "usage_db_unreadable":
        return "用量库读不了：%s" % (detail or "未知错误")
    return detail or ("用量暂时无法计算（%s）" % code)


# 组织配额批量聚合与 /api/quotas 用量读取共用的日汇总必需列：缺列属于用量读不了，不能当 0 可读。
_USAGE_DAILY_REQUIRED_COLUMNS = (
    "day", "org_id", "model", "calls", "tokens_in", "tokens_out", "cached_tokens",
)


def usage_read_status(usage_db: str | None, offset_minutes: int) -> tuple[str, str | None, str | None]:
    """检查用量库能否按当前统计时区与必需列计算用量：返回 (status, reason, reason_text)。"""
    from server.usage import summary as usage_summary

    def probe(conn: sqlite3.Connection) -> None:
        usage_summary._check_meta(conn, offset_minutes)
        present = {info[1] for info in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        missing = [column for column in _USAGE_DAILY_REQUIRED_COLUMNS if column not in present]
        if missing:
            raise usage_summary.UsageSummaryError(
                "usage_summary_not_ready",
                "用量汇总表缺少必需列（" + "、".join(missing) + "），请先运行 admin migrate --usage 补齐",
            )

    try:
        usage_summary._with_conn(usage_db, probe)
    except usage_summary.UsageSummaryError as exc:
        return "unavailable", exc.code, _usage_error_text(exc.code, exc.detail)
    return "ok", None, None


def _registry_policy_status(registry_db: str | None) -> tuple[str, str | None, str | None]:
    """检查登记库能否读取配额策略表：返回 (status, reason, reason_text)。"""
    if not registry_db or not Path(registry_db).exists():
        return (
            "unavailable",
            "registry_not_configured",
            "登记库未配置或文件不存在，暂时无法读取配额策略；请配置 GATEWAY_REGISTRY_SQLITE_PATH",
        )
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as exc:
        return "unavailable", "registry_unreadable", "登记库读不了（%s）" % type(exc).__name__
    try:
        if not _table_exists(conn, "quota_policies"):
            return (
                "unavailable",
                "quota_policies_not_ready",
                "登记库还没有配额策略表（quota_policies），请先运行 admin migrate --registry <登记库路径> 补齐",
            )
        conn.execute("SELECT 1 FROM quota_policies LIMIT 0").fetchall()
    except sqlite3.Error as exc:
        return "unavailable", "registry_unreadable", "登记库读不了（%s）" % type(exc).__name__
    finally:
        conn.close()
    return "ok", None, None


def _unavailable_policy(policy: dict[str, Any], reason: str, reason_text: str) -> dict[str, Any]:
    """用量不可读时的策略行：保留上限等静态字段，用量相关字段置 null，不伪造 0。"""
    policy["usage_status"] = "unavailable"
    policy["usage_reason"] = reason
    policy["usage_reason_text"] = reason_text
    policy["usage"] = None
    policy["used_percent"] = None
    policy["remaining"] = None
    policy["over_by"] = None
    policy["expected_exhaust_at"] = None
    policy["expected_exhaust_dimension"] = None
    return policy


def read_quotas_status(
    registry_db: str | None,
    admin_db: str | None,
    usage_db: str | None,
    *,
    now: datetime | None = None,
    offset_minutes: int | None = None,
) -> dict[str, Any]:
    """带读取状态的配额策略：区分「未配置」与「暂时算不出来」（#480 AC-1/AC-2）。"""
    from server.usage.summary import reporting_offset_minutes

    status, reason, reason_text = _registry_policy_status(registry_db)
    if status != "ok":
        return {
            "status": "unavailable",
            "reason": reason,
            "reason_text": reason_text,
            "policies": [],
        }
    offset = reporting_offset_minutes(registry_db) if offset_minutes is None else int(offset_minutes)
    usage_status, usage_reason, usage_reason_text = usage_read_status(usage_db, offset)
    conn = _ro(registry_db)
    if conn is None:
        return {
            "status": "unavailable",
            "reason": "registry_unreadable",
            "reason_text": "登记库读不了：无法打开配额策略库",
            "policies": [],
        }
    policies: list[dict[str, Any]] = []
    try:
        for row in conn.execute(
            "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"
        ).fetchall():
            policy = dict(row)
            if usage_status != "ok":
                policies.append(_unavailable_policy(policy, str(usage_reason), str(usage_reason_text)))
                continue
            period = str(policy.get("period") or "month")
            usage = _scope_usage(
                usage_db, admin_db, str(policy["scope_kind"]), str(policy["scope_id"]),
                period,
                registry_db=registry_db,
                offset_minutes=offset,
            )
            policy["usage_status"] = "ok"
            policy["usage_reason"] = None
            policy["usage_reason_text"] = None
            _decorate_policy(policy, usage, period, now=now, offset=offset)
            policies.append(policy)
    except sqlite3.Error:
        return {
            "status": "unavailable",
            "reason": "registry_unreadable",
            "reason_text": "登记库读不了：读取配额策略失败",
            "policies": [],
        }
    finally:
        conn.close()
    return {"status": "ok", "reason": None, "reason_text": None, "policies": policies}


def _org_usages_batch(
    usage_db: str | None,
    admin_db: str | None,
    registry_db: str | None,
    policies: list[dict[str, Any]],
    *,
    offset_minutes: int,
) -> dict[str, dict[str, int]]:
    """按组织批量聚合当前周期用量（一次按周期边界分组查询，避免逐组织 N+1）。"""
    result: dict[str, dict[str, int]] = {}
    conn = _ro(usage_db)
    if conn is None:
        raise sqlite3.OperationalError("无法打开用量库")
    try:
        present = {info[1] for info in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        ep_expr = "endpoint_id" if "endpoint_id" in present else "''"
        provider_expr = "provider" if "provider" in present else "''"
        lookup = _price_lookup(admin_db)
        endpoints, provider_ids = load_registry_usage_context(registry_db)
        by_bounds: dict[tuple[str | None, str | None], list[str]] = {}
        for policy in policies:
            period = str(policy.get("period") or "month")
            bounds = _period_bounds(period, offset_minutes)
            by_bounds.setdefault(bounds, []).append(str(policy["scope_id"]))
        for (start, end), org_ids in by_bounds.items():
            placeholders = ",".join("?" for _ in org_ids)
            where = f"org_id IN ({placeholders})"
            args: list[Any] = list(org_ids)
            if start and end:
                where += " AND day >= ? AND day <= ?"
                args.extend([start, end])
            rows = conn.execute(
                f"SELECT org_id, model, {ep_expr} AS endpoint_id, {provider_expr} AS provider, "
                "COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(tokens_in),0) AS ti, "
                "COALESCE(SUM(tokens_out),0) AS to_, COALESCE(SUM(cached_tokens),0) AS cached "
                f"FROM usage_daily WHERE {where} GROUP BY org_id, model, {ep_expr}, {provider_expr}",
                args,
            ).fetchall()
            for row in rows:
                org_id = str(row["org_id"] or "")
                if not org_id:
                    continue
                out = result.setdefault(
                    org_id,
                    {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
                )
                calls = int(row["calls"] or 0)
                ti = int(row["ti"] or 0)
                to_ = int(row["to_"] or 0)
                cached = min(int(row["cached"] or 0), ti)
                out["requests"] += calls
                out["tokens"] += ti + to_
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
                    out["unpriced_tokens"] += ti + to_
                    continue
                out["spent_micros"] += estimate_cost_micros(price, ti, to_, cached)
    finally:
        conn.close()
    return result


_CONTRACT_ZERO_USAGE = {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}


def read_org_quota_map(
    registry_db: str | None,
    admin_db: str | None,
    usage_db: str | None,
    org_ids: list[str],
    *,
    now: datetime | None = None,
    offset_minutes: int | None = None,
) -> dict[str, dict[str, Any]]:
    """组织四类读取面共用的配额状态对象（按组织 id 映射）。

    - ok：带与 /api/quotas 同字段的策略行；
    - not_configured：策略可读且该组织没有组织级策略行；
    - unavailable：配额策略或用量读不了，policy 保留上限、用量相关字段为 null。
    """
    from server.usage.summary import reporting_offset_minutes

    wanted = [str(org_id) for org_id in org_ids]
    status, reason, reason_text = _registry_policy_status(registry_db)
    if status != "ok":
        return {
            org_id: {"status": "unavailable", "reason": reason, "reason_text": reason_text, "policy": None}
            for org_id in wanted
        }
    result: dict[str, dict[str, Any]] = {
        org_id: {"status": "not_configured", "reason": None, "reason_text": None, "policy": None}
        for org_id in wanted
    }
    offset = reporting_offset_minutes(registry_db) if offset_minutes is None else int(offset_minutes)
    conn = _ro(registry_db)
    if conn is None:
        return {
            org_id: {"status": "unavailable", "reason": "registry_unreadable",
                     "reason_text": "登记库读不了：无法打开配额策略库", "policy": None}
            for org_id in wanted
        }
    wanted_set = set(wanted)
    try:
        org_policies = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM quota_policies WHERE scope_kind = 'org' ORDER BY scope_id"
            ).fetchall()
            if str(row["scope_id"]) in wanted_set
        ]
    except sqlite3.Error:
        return {
            org_id: {"status": "unavailable", "reason": "registry_unreadable",
                     "reason_text": "登记库读不了：读取配额策略失败", "policy": None}
            for org_id in wanted
        }
    finally:
        conn.close()
    if not org_policies:
        return result
    usage_status, usage_reason, usage_reason_text = usage_read_status(usage_db, offset)
    if usage_status != "ok":
        for policy in org_policies:
            _unavailable_policy(policy, str(usage_reason), str(usage_reason_text))
            result[str(policy["scope_id"])] = {
                "status": "unavailable",
                "reason": usage_reason,
                "reason_text": usage_reason_text,
                "policy": policy,
            }
        return result
    try:
        usages = _org_usages_batch(
            usage_db, admin_db, registry_db, org_policies, offset_minutes=offset
        )
    except sqlite3.Error as exc:
        # 批量用量读取失败必须失败关闭：不静默归零，保留上限等静态字段、用量相关字段置 null。
        reason = "usage_db_unreadable"
        reason_text = _usage_error_text(reason, str(exc))
        for policy in org_policies:
            _unavailable_policy(policy, reason, reason_text)
            result[str(policy["scope_id"])] = {
                "status": "unavailable",
                "reason": reason,
                "reason_text": reason_text,
                "policy": policy,
            }
        return result
    for policy in org_policies:
        org_id = str(policy["scope_id"])
        period = str(policy.get("period") or "month")
        policy["usage_status"] = "ok"
        policy["usage_reason"] = None
        policy["usage_reason_text"] = None
        _decorate_policy(
            policy, usages.get(org_id, dict(_CONTRACT_ZERO_USAGE)), period, now=now, offset=offset
        )
        result[org_id] = {"status": "ok", "reason": None, "reason_text": None, "policy": policy}
    return result


_SPEND_GROUP_COLUMNS = {
    "org": "org_id",
    "team": "team_id",
    "project": "project_id",
    "user": "user_id",
    "agent": "agent_id",
    "key": "virtual_key_id",
    "model": "model",
}


def estimate_cost_micros(price: dict[str, Any], tokens_in: int, tokens_out: int, cached: int) -> int:
    """按最新模型价格估算一次聚合行的花费（micros）；口径与配额用量估算一致。"""
    def rate(short: str, long: str) -> int:
        if short in price:
            return int(price[short])
        return int(price.get(long) or 0)

    input_price = rate("input", "input_price_micros")
    output_price = rate("output", "output_price_micros")
    cache_read_price = rate("cache_read", "cache_read_price_micros")
    cached = min(max(cached, 0), max(tokens_in, 0))
    return (
        (max(tokens_in, 0) - cached) * input_price
        + cached * cache_read_price
        + max(tokens_out, 0) * output_price
    ) // 1_000_000


def estimate_usage_cost(
    admin_db: str | None,
    model: str | None,
    tokens_in: Any,
    tokens_out: Any,
    cached_tokens: Any,
    *,
    endpoint_id: str | None = None,
    provider_id: str | None = None,
    native_format: str | None = None,
    ts: str | None = None,
) -> dict[str, Any] | None:
    """按统一判价入口估算单次调用的花费；没有价格返回 None（未计价）。"""
    name = str(model or "")
    if not name:
        return None
    ts_unix = int(time.time())
    if ts is not None:
        normalized = normalize_rfc3339_utc(ts)
        parsed = unix_from_normalized_utc(normalized) if normalized else None
        if parsed is None:
            return None
        ts_unix = parsed
    price = PriceLookup.load(admin_db, ts_unix).resolve(
        name,
        endpoint_id=str(endpoint_id or ""),
        provider_id=provider_id,
        native_format=native_format,
    )
    if price is None:
        return None
    try:
        ti = max(int(tokens_in or 0), 0)
        to = max(int(tokens_out or 0), 0)
        cached = min(max(int(cached_tokens or 0), 0), ti)
    except (TypeError, ValueError):
        return None
    return {
        "estimated_cost_micros": estimate_cost_micros(price, ti, to, cached),
        "currency": price.get("currency") or "USD",
    }


def spend_breakdown(
    usage_db: str | None,
    admin_db: str | None,
    *,
    window_days: Any = None,
    window_hours: Any = None,
    from_day: Any = None,
    to_day: Any = None,
    group_by: str = "agent",
    filters: dict[str, Any] | None = None,
    limit: Any = 10,
    offset_minutes: int = 0,
    registry_db: str | None = None,
) -> dict[str, Any]:
    """按单一维度汇总用量并估算花费（Top 榜），只读 usage_daily 与价格表。"""
    from server.usage import summary as usage_summary

    dim = str(group_by or "agent").strip()
    if dim not in _SPEND_GROUP_COLUMNS:
        raise usage_summary.UsageSummaryError(
            "invalid_parameters",
            "group_by 只能取 org / team / project / user / agent / key / model",
        )
    try:
        lim = int(limit)
    except (TypeError, ValueError) as exc:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数") from exc
    if lim < 1 or lim > 100:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数")
    start, end, days = usage_summary.resolve_range(
        window_days=window_days,
        window_hours=window_hours,
        from_day=from_day,
        to_day=to_day,
        offset_minutes=offset_minutes,
    )
    applied = usage_summary._parse_filters(filters or {})
    column = _SPEND_GROUP_COLUMNS[dim]
    out = {
        "from_day": start,
        "to_day": end,
        "window_days": days,
        "group_by": dim,
        "rows": [],
        "totals": {"calls": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
        "total_groups": 0,
        "limit": lim,
        "truncated": False,
        "filters": applied,
        "timezone_offset_minutes": offset_minutes,
        "timezone_label": usage_summary.offset_label(offset_minutes),
    }
    conn = _ro(usage_db)
    if conn is None:
        return out
    try:
        usage_summary._check_meta(conn, offset_minutes)
        present = {row[1] for row in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        if column not in present:
            return out
        where, args = usage_summary._where(start, end, applied)
        clauses = [where]
        if dim != "org":
            clauses.append(f"{column} IS NOT NULL AND {column} != ''")
        where_sql = " AND ".join(clauses)
        ep_expr = "endpoint_id" if "endpoint_id" in present else "''"
        provider_expr = "provider" if "provider" in present else "''"
        rows = conn.execute(
            f"SELECT {column} AS group_id, model, {ep_expr} AS endpoint_id,"
            f" {provider_expr} AS provider, COALESCE(SUM(calls),0) AS calls, "
            "COALESCE(SUM(tokens_in),0) AS ti, COALESCE(SUM(tokens_out),0) AS to_, "
            "COALESCE(SUM(cached_tokens),0) AS cached "
            f"FROM usage_daily WHERE {where_sql} GROUP BY {column}, model, {ep_expr}, {provider_expr}",
            args,
        ).fetchall()
    except sqlite3.Error as exc:
        if isinstance(exc, sqlite3.OperationalError):
            raise usage_summary.UsageSummaryError("usage_db_unreadable", str(exc)) from exc
        raise
    finally:
        conn.close()
    lookup = _price_lookup(admin_db)
    endpoints, provider_ids = load_registry_usage_context(registry_db)
    grouped: dict[str, dict[str, int]] = {}
    totals = {"calls": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}
    for row in rows:
        gid = str(row["group_id"] or "")
        calls = int(row["calls"] or 0)
        ti = int(row["ti"] or 0)
        to_ = int(row["to_"] or 0)
        cached = int(row["cached"] or 0)
        tokens = ti + to_
        bucket = grouped.setdefault(
            gid, {"calls": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}
        )
        bucket["calls"] += calls
        bucket["tokens"] += tokens
        totals["calls"] += calls
        totals["tokens"] += tokens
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
            bucket["unpriced_tokens"] += tokens
            totals["unpriced_tokens"] += tokens
            continue
        cost = estimate_cost_micros(price, ti, to_, cached)
        bucket["spent_micros"] += cost
        totals["spent_micros"] += cost
    ordered = sorted(
        grouped.items(),
        key=lambda item: (-item[1]["spent_micros"], -item[1]["calls"], item[0]),
    )
    out["total_groups"] = len(ordered)
    out["truncated"] = len(ordered) > lim
    out["rows"] = [{"id": gid, **values} for gid, values in ordered[:lim]]
    out["totals"] = totals
    return out


_UNPRICED_REASONS = ("missing_price", "missing_tokens", "missing_endpoint")


def unpriced_breakdown(
    usage_db: str | None,
    admin_db: str | None,
    *,
    window_days: Any = None,
    window_hours: Any = None,
    from_day: Any = None,
    to_day: Any = None,
    group_by: str = "model",
    reason: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: Any = 20,
    offset_minutes: int = 0,
    registry_db: str | None = None,
) -> dict[str, Any]:
    """未计价跟踪（M5.9）：按单一维度统计缺价格 / 缺令牌数 / 无接入点的调用与未计价占比，只读。"""
    from server.usage import summary as usage_summary

    dim = str(group_by or "model").strip()
    if dim not in _SPEND_GROUP_COLUMNS:
        raise usage_summary.UsageSummaryError(
            "invalid_parameters",
            "group_by 只能取 org / team / project / user / agent / key / model",
        )
    wanted_reason = str(reason or "").strip()
    if wanted_reason and wanted_reason not in _UNPRICED_REASONS:
        raise usage_summary.UsageSummaryError(
            "invalid_parameters",
            "reason 只能取 missing_price / missing_tokens / missing_endpoint",
        )
    try:
        lim = int(limit)
    except (TypeError, ValueError) as exc:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数") from exc
    if lim < 1 or lim > 100:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数")
    start, end, days = usage_summary.resolve_range(
        window_days=window_days,
        window_hours=window_hours,
        from_day=from_day,
        to_day=to_day,
        offset_minutes=offset_minutes,
    )
    applied = usage_summary._parse_filters(filters or {})
    column = _SPEND_GROUP_COLUMNS[dim]
    totals: dict[str, Any] = {
        "calls": 0,
        "tokens": 0,
        "unpriced_calls": 0,
        "unpriced_tokens": 0,
        "unpriced_ratio": None,
        "by_reason": {name: 0 for name in _UNPRICED_REASONS},
    }
    out = {
        "from_day": start,
        "to_day": end,
        "window_days": days,
        "group_by": dim,
        "reason": wanted_reason or None,
        "rows": [],
        "totals": totals,
        "total_groups": 0,
        "limit": lim,
        "truncated": False,
        "filters": applied,
        "timezone_offset_minutes": offset_minutes,
        "timezone_label": usage_summary.offset_label(offset_minutes),
    }
    conn = _ro(usage_db)
    if conn is None:
        return out
    try:
        usage_summary._check_meta(conn, offset_minutes)
        present = {row[1] for row in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        if column not in present:
            return out
        has_nc = "not_captured" in present
        has_ep = "endpoint_id" in present
        has_st = "status_code" in present
        ep_expr = "endpoint_id" if has_ep else "''"
        st_expr = "status_code" if has_st else "0"
        provider_expr = "provider" if "provider" in present else "''"
        nc_expr = "COALESCE(SUM(not_captured),0)" if has_nc else "0"
        where, args = usage_summary._where(start, end, applied)
        clauses = [where]
        if dim != "org":
            clauses.append(f"{column} IS NOT NULL AND {column} != ''")
        where_sql = " AND ".join(clauses)
        rows = conn.execute(
            f"SELECT {column} AS group_id, model, {ep_expr} AS endpoint_id,"
            f" {provider_expr} AS provider, {st_expr} AS status_code, "
            f"COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(tokens_in),0) AS ti, "
            f"COALESCE(SUM(tokens_out),0) AS to_, {nc_expr} AS nc "
            f"FROM usage_daily WHERE {where_sql} "
            f"GROUP BY {column}, model, {ep_expr}, {provider_expr}, {st_expr}",
            args,
        ).fetchall()
    except sqlite3.Error as exc:
        if isinstance(exc, sqlite3.OperationalError):
            raise usage_summary.UsageSummaryError("usage_db_unreadable", str(exc)) from exc
        raise
    finally:
        conn.close()
    lookup = _price_lookup(admin_db)
    endpoints, provider_ids = load_registry_usage_context(registry_db)
    grouped: dict[str, dict[str, Any]] = {}
    by_reason_totals = {name: 0 for name in _UNPRICED_REASONS}
    for row in rows:
        gid = str(row["group_id"] or "")
        calls = int(row["calls"] or 0)
        tokens = int(row["ti"] or 0) + int(row["to_"] or 0)
        not_captured = int(row["nc"] or 0)
        endpoint = str(row["endpoint_id"] or "")
        status = int(row["status_code"] or 0)
        provider_id, native_format = resolve_usage_provider(
            endpoints, provider_ids, endpoint, row["provider"]
        )
        price = lookup.resolve(
            str(row["model"] or ""),
            endpoint_id=endpoint,
            provider_id=provider_id,
            native_format=native_format,
        )
        price_missing = price is None
        missing_endpoint_calls = calls if (endpoint == "" and status >= 400) else 0
        reasons: list[str] = []
        row_unpriced_calls = 0
        row_unpriced_tokens = 0
        if price_missing:
            reasons.append("missing_price")
            row_unpriced_calls = max(row_unpriced_calls, calls)
            row_unpriced_tokens = tokens
        if not_captured > 0:
            reasons.append("missing_tokens")
            row_unpriced_calls = max(row_unpriced_calls, not_captured)
        if missing_endpoint_calls > 0:
            reasons.append("missing_endpoint")
            row_unpriced_calls = max(row_unpriced_calls, missing_endpoint_calls)
        bucket = grouped.setdefault(
            gid,
            {
                "calls": 0,
                "tokens": 0,
                "unpriced_calls": 0,
                "unpriced_tokens": 0,
                "reasons": set(),
                "by_reason": {name: 0 for name in _UNPRICED_REASONS},
            },
        )
        bucket["calls"] += calls
        bucket["tokens"] += tokens
        totals["calls"] += calls
        totals["tokens"] += tokens
        if reasons:
            bucket["unpriced_calls"] += row_unpriced_calls
            bucket["unpriced_tokens"] += row_unpriced_tokens
            totals["unpriced_calls"] += row_unpriced_calls
            totals["unpriced_tokens"] += row_unpriced_tokens
            for name in reasons:
                bucket["reasons"].add(name)
            if "missing_price" in reasons:
                bucket["by_reason"]["missing_price"] += calls
                by_reason_totals["missing_price"] += calls
            if "missing_tokens" in reasons:
                bucket["by_reason"]["missing_tokens"] += not_captured
                by_reason_totals["missing_tokens"] += not_captured
            if "missing_endpoint" in reasons:
                bucket["by_reason"]["missing_endpoint"] += missing_endpoint_calls
                by_reason_totals["missing_endpoint"] += missing_endpoint_calls
    def ratio(unpriced: int, tokens: int) -> float | None:
        if tokens <= 0:
            return None
        return round(unpriced / tokens, 6)

    totals["unpriced_ratio"] = ratio(totals["unpriced_tokens"], totals["tokens"])
    totals["by_reason"] = by_reason_totals
    filtered = [
        (gid, values)
        for gid, values in grouped.items()
        if values["reasons"] and (not wanted_reason or wanted_reason in values["reasons"])
    ]
    filtered.sort(key=lambda item: (-item[1]["unpriced_tokens"], -item[1]["unpriced_calls"], item[0]))
    out["total_groups"] = len(filtered)
    out["truncated"] = len(filtered) > lim
    out["rows"] = [
        {
            "id": gid,
            "calls": values["calls"],
            "tokens": values["tokens"],
            "unpriced_calls": values["unpriced_calls"],
            "unpriced_tokens": values["unpriced_tokens"],
            "unpriced_ratio": ratio(values["unpriced_tokens"], values["tokens"]),
            "reasons": [name for name in _UNPRICED_REASONS if name in values["reasons"]],
            "by_reason": values["by_reason"],
        }
        for gid, values in filtered[:lim]
    ]
    return out


_QUOTA_FIELDS = (
    "max_requests",
    "max_tokens",
    "max_amount_micros",
    "rpm",
    "tpm",
    "concurrency",
)

_QUOTA_FIELD_LABELS = {
    "max_amount_micros": "金额上限",
    "max_tokens": "令牌上限",
    "max_requests": "请求上限",
    "rpm": "每分钟请求数",
    "tpm": "每分钟令牌数",
    "concurrency": "并发上限",
}

_QUOTA_KIND_LABELS = {
    "org": "组织",
    "team": "团队",
    "team_member": "团队成员",
    "project": "项目",
    "user": "用户",
    "key": "密钥",
    "agent": "Agent",
}

_IDENTITY_MODEL_TABLES = {
    "users": ("id", "tenant_id", "kind", "login_name", "display_name", "enabled", "status"),
    "organization_memberships": ("user_id", "organization_id", "user_role", "enabled"),
    "teams": ("id", "tenant_id", "organization_id", "name", "team_alias", "description", "enabled"),
    "team_memberships": ("team_id", "user_id", "role", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "project_alias", "name", "description", "enabled"),
    "agents": ("id", "tenant_id", "name", "enabled", "kill_switch"),
}
_KEY_OWNERSHIP_COLUMNS = (
    "user_id",
    "organization_id",
    "team_id",
    "project_id",
    "agent_id",
    "is_service_account",
)
_TEAM_MEMBER_SCOPE_ID_RE = re.compile(r"^[a-z0-9_-]+:[a-z0-9_-]+$")
_TEAM_MEMBER_SCOPE_ID_HINT = "团队成员 scope_id 必须是「团队编号:用户编号」（team_id:user_id）"
_IDENTITY_MIGRATION_HINT = "身份库缺少新身份模型表或列"


def _quota_child_label(kind: str, scope_id: str) -> str:
    return f"{_QUOTA_KIND_LABELS.get(kind, kind)} {scope_id}"


def _quota_parent_label(kind: str, scope_id: str) -> str:
    # 保留 kind 英文标记（既有调用方与审计文案兼容），并点名中文层名。
    return f"{kind} {scope_id}（{_QUOTA_KIND_LABELS.get(kind, kind)} {scope_id}）"


def _identity_model_missing(conn: sqlite3.Connection) -> list[str]:
    """新身份模型表或密钥归属列缺失清单（与 #137 同一套要求）；就绪返回空列表。"""
    missing: list[str] = []
    for table, columns in _IDENTITY_MODEL_TABLES.items():
        if not _table_exists(conn, table):
            missing.append(table)
            continue
        present = _quota_columns(conn, table)
        if not set(columns).issubset(present):
            missing.append(table)
    if not set(_KEY_OWNERSHIP_COLUMNS).issubset(_quota_columns(conn, "virtual_keys")):
        missing.append("virtual_keys(新归属列)")
    return missing


def identity_model_missing(keys_db: str | None) -> list[str]:
    """按身份库路径检查新身份模型表/列是否就绪；读不了也视为未就绪（失败关闭）。"""
    conn = _ro(keys_db)
    if conn is None:
        return ["keys_db"]
    try:
        return _identity_model_missing(conn)
    finally:
        conn.close()


def team_member_migration_note(keys_db: str | None) -> str | None:
    """旧身份库未就绪时给配额列表的迁移提示；就绪返回 None。"""
    missing = identity_model_missing(keys_db)
    if not missing:
        return None
    return (
        _IDENTITY_MIGRATION_HINT + "（缺：" + "、".join(missing) + "），团队成员预算已隐藏；"
        "先运行 admin migrate --keys <path> 补齐"
    )

def _quota_violation(child_label: str, child: dict[str, Any], parent_label: str, parent: dict[str, Any]) -> str | None:
    """下层上限不得超过上层：None 继承跳过；-1 不限只允许上层也不限或更高。"""
    for field in _QUOTA_FIELDS:
        child_value = child.get(field)
        parent_value = parent.get(field)
        if child_value is None or parent_value is None:
            continue
        try:
            child_value = int(child_value)
            parent_value = int(parent_value)
        except (TypeError, ValueError):
            continue
        if parent_value == -1:
            continue
        if child_value == -1 or child_value > parent_value:
            label = _QUOTA_FIELD_LABELS.get(field, field)
            return (
                f"{child_label} 的 {label}（{child_value}）超过了上级 {parent_label} 的上限（{parent_value}）"
            )
    return None


def _quota_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _quota_policies(registry_conn: sqlite3.Connection | None) -> dict[tuple[str, str], dict[str, Any]]:
    if registry_conn is None or not _table_exists(registry_conn, "quota_policies"):
        return {}
    return {
        (str(row["scope_kind"]), str(row["scope_id"])): dict(row)
        for row in registry_conn.execute("SELECT * FROM quota_policies").fetchall()
    }


def _check_quota_hierarchy(
    keys_conn: sqlite3.Connection,
    registry_conn: sqlite3.Connection | None,
    kind: str,
    scope_id: str,
    op: dict[str, Any],
) -> str | None:
    """配额层级校验：team ≤ org；project ≤ team ≤ org；team_member ≤ team ≤ org；key ≤ 各自上层。"""
    existing = _quota_policies(registry_conn)
    candidate = {field: op.get(field) for field in _QUOTA_FIELDS}
    policies = dict(existing)
    policies[(kind, scope_id)] = candidate

    def policy_of(parent_kind: str, parent_id: str) -> dict[str, Any] | None:
        return policies.get((parent_kind, parent_id))

    def team_org(team_id: str) -> str | None:
        if "organization_id" not in _quota_columns(keys_conn, "teams"):
            return None
        row = keys_conn.execute("SELECT organization_id FROM teams WHERE id=?", (team_id,)).fetchone()
        return row[0] if row is not None else None

    def project_team(project_id: str) -> str | None:
        if "team_id" not in _quota_columns(keys_conn, "projects"):
            return None
        row = keys_conn.execute("SELECT team_id FROM projects WHERE id=?", (project_id,)).fetchone()
        return row[0] if row is not None else None

    def check_ancestors(child_kind: str, child_id: str, child_label: str, chain: list[tuple[str, str]]) -> str | None:
        child_policy = policies.get((child_kind, child_id))
        if child_policy is None:
            return None
        for parent_kind, parent_id in chain:
            parent_policy = policy_of(parent_kind, parent_id)
            if parent_policy is None:
                continue
            problem = _quota_violation(
                child_label,
                child_policy,
                _quota_parent_label(parent_kind, parent_id),
                parent_policy,
            )
            if problem:
                return problem
        return None

    # 1) 本层对上级
    if kind == "team":
        org_id = team_org(scope_id)
        if org_id:
            problem = check_ancestors("team", scope_id, _quota_child_label("team", scope_id), [("org", org_id)])
            if problem:
                return problem
    elif kind == "project":
        team_id = project_team(scope_id)
        if team_id:
            chain = [("team", team_id)]
            org_id = team_org(team_id)
            if org_id:
                chain.append(("org", org_id))
            problem = check_ancestors("project", scope_id, _quota_child_label("project", scope_id), chain)
            if problem:
                return problem
    elif kind == "team_member":
        team_id = scope_id.split(":", 1)[0]
        chain = [("team", team_id)]
        org_id = team_org(team_id)
        if org_id:
            chain.append(("org", org_id))
        problem = check_ancestors("team_member", scope_id, _quota_child_label("team_member", scope_id), chain)
        if problem:
            return problem
    elif kind == "key":
        columns = _quota_columns(keys_conn, "virtual_keys")
        row = keys_conn.execute(
            "SELECT * FROM virtual_keys WHERE id=?", (scope_id,)
        ).fetchone()
        if row is not None:
            row_map = dict(row)
            chain: list[tuple[str, str]] = []
            if "project_id" in columns and row_map.get("project_id"):
                chain.append(("project", str(row_map["project_id"])))
            team_id = str(row_map["team_id"]) if "team_id" in columns and row_map.get("team_id") else None
            user_id = str(row_map["user_id"]) if "user_id" in columns and row_map.get("user_id") else None
            if team_id:
                chain.append(("team", team_id))
                org_id = team_org(team_id)
                if org_id:
                    chain.append(("org", org_id))
            if team_id and user_id:
                chain.append(("team_member", f"{team_id}:{user_id}"))
            if user_id:
                chain.append(("user", user_id))
            if "organization_id" in columns and row_map.get("organization_id"):
                org_id = str(row_map["organization_id"])
                if ("org", org_id) not in chain:
                    chain.append(("org", org_id))
            if "agent_id" in columns and row_map.get("agent_id"):
                chain.append(("agent", str(row_map["agent_id"])))
            problem = check_ancestors("key", scope_id, _quota_child_label("key", scope_id), chain)
            if problem:
                return problem

    # 2) 改上层时，检查已有下层策略（含跨过无策略中间层的孙级策略）
    if kind == "org":
        team_ids: set[str] = set()
        if "organization_id" in _quota_columns(keys_conn, "teams"):
            team_ids = {
                str(row[0])
                for row in keys_conn.execute(
                    "SELECT id FROM teams WHERE organization_id=?", (scope_id,)
                ).fetchall()
            }
        project_ids: set[str] = set()
        if "team_id" in _quota_columns(keys_conn, "projects"):
            for team_id in sorted(team_ids):
                project_ids |= {
                    str(row[0])
                    for row in keys_conn.execute(
                        "SELECT id FROM projects WHERE team_id=?", (team_id,)
                    ).fetchall()
                }
        for team_id in sorted(team_ids):
            child = policy_of("team", team_id)
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("team", team_id), child, _quota_parent_label("org", scope_id), candidate
            )
            if problem:
                return problem
        for project_id in sorted(project_ids):
            child = policy_of("project", project_id)
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("project", project_id), child, _quota_parent_label("org", scope_id), candidate
            )
            if problem:
                return problem
        for (child_kind, child_id), child in existing.items():
            if child_kind != "team_member":
                continue
            if not any(child_id.startswith(team_id + ":") for team_id in team_ids):
                continue
            problem = _quota_violation(
                _quota_child_label("team_member", child_id), child, _quota_parent_label("org", scope_id), candidate
            )
            if problem:
                return problem
        key_columns = _quota_columns(keys_conn, "virtual_keys")
        key_ids: set[str] = set()
        if "organization_id" in key_columns:
            key_ids |= {
                str(row[0])
                for row in keys_conn.execute(
                    "SELECT id FROM virtual_keys WHERE organization_id=?", (scope_id,)
                ).fetchall()
            }
        if "team_id" in key_columns:
            for team_id in sorted(team_ids):
                key_ids |= {
                    str(row[0])
                    for row in keys_conn.execute(
                        "SELECT id FROM virtual_keys WHERE team_id=?", (team_id,)
                    ).fetchall()
                }
        if "project_id" in key_columns:
            for project_id in sorted(project_ids):
                key_ids |= {
                    str(row[0])
                    for row in keys_conn.execute(
                        "SELECT id FROM virtual_keys WHERE project_id=?", (project_id,)
                    ).fetchall()
                }
        for key_id in sorted(key_ids):
            child = policy_of("key", key_id)
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("key", key_id), child, _quota_parent_label("org", scope_id), candidate
            )
            if problem:
                return problem
    elif kind == "team":
        project_ids: set[str] = set()
        if "team_id" in _quota_columns(keys_conn, "projects"):
            project_ids = {
                str(row[0])
                for row in keys_conn.execute(
                    "SELECT id FROM projects WHERE team_id=?", (scope_id,)
                ).fetchall()
            }
        for project_id in sorted(project_ids):
            child = policy_of("project", project_id)
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("project", project_id), child, _quota_parent_label("team", scope_id), candidate
            )
            if problem:
                return problem
        prefix = scope_id + ":"
        for (child_kind, child_id), child in existing.items():
            if child_kind == "team_member" and child_id.startswith(prefix):
                problem = _quota_violation(
                    _quota_child_label("team_member", child_id), child, _quota_parent_label("team", scope_id), candidate
                )
                if problem:
                    return problem
        key_columns = _quota_columns(keys_conn, "virtual_keys")
        key_ids: set[str] = set()
        if "team_id" in key_columns:
            key_ids |= {
                str(row[0])
                for row in keys_conn.execute(
                    "SELECT id FROM virtual_keys WHERE team_id=?", (scope_id,)
                ).fetchall()
            }
        if "project_id" in key_columns:
            for project_id in sorted(project_ids):
                key_ids |= {
                    str(row[0])
                    for row in keys_conn.execute(
                        "SELECT id FROM virtual_keys WHERE project_id=?", (project_id,)
                    ).fetchall()
                }
        for key_id in sorted(key_ids):
            child = policy_of("key", key_id)
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("key", key_id), child, _quota_parent_label("team", scope_id), candidate
            )
            if problem:
                return problem
    elif kind == "team_member":
        parts = scope_id.split(":", 1)
        if len(parts) == 2 and parts[0] and parts[1]:
            team_id, user_id = parts
            key_columns = _quota_columns(keys_conn, "virtual_keys")
            if "team_id" in key_columns and "user_id" in key_columns:
                key_ids = {
                    str(row[0])
                    for row in keys_conn.execute(
                        "SELECT id FROM virtual_keys WHERE team_id=? AND user_id=?", (team_id, user_id)
                    ).fetchall()
                }
                for key_id in sorted(key_ids):
                    child = policy_of("key", key_id)
                    if child is None:
                        continue
                    problem = _quota_violation(
                        _quota_child_label("key", key_id),
                        child,
                        _quota_parent_label("team_member", scope_id),
                        candidate,
                    )
                    if problem:
                        return problem
    elif kind == "project" and "project_id" in _quota_columns(keys_conn, "virtual_keys"):
        keys = keys_conn.execute(
            "SELECT id FROM virtual_keys WHERE project_id=?", (scope_id,)
        ).fetchall()
        for (key_id,) in keys:
            child = policy_of("key", str(key_id))
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("key", str(key_id)), child, _quota_parent_label("project", scope_id), candidate
            )
            if problem:
                return problem
    elif kind == "user" and "user_id" in _quota_columns(keys_conn, "virtual_keys"):
        keys = keys_conn.execute(
            "SELECT id FROM virtual_keys WHERE user_id=?", (scope_id,)
        ).fetchall()
        for (key_id,) in keys:
            child = policy_of("key", str(key_id))
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("key", str(key_id)), child, _quota_parent_label("user", scope_id), candidate
            )
            if problem:
                return problem
    elif kind == "agent" and "agent_id" in _quota_columns(keys_conn, "virtual_keys"):
        keys = keys_conn.execute(
            "SELECT id FROM virtual_keys WHERE agent_id=?", (scope_id,)
        ).fetchall()
        for (key_id,) in keys:
            child = policy_of("key", str(key_id))
            if child is None:
                continue
            problem = _quota_violation(
                _quota_child_label("key", str(key_id)), child, _quota_parent_label("agent", scope_id), candidate
            )
            if problem:
                return problem
    return None


# ─── 写入前跨库校验（供 change_routes 调用）────────────────────────────────────


def _check_key_allowed_models_exist(ops: list[Any], registry_conn: sqlite3.Connection | None) -> str | None:
    """key.create / key.set_allowed_models 的 allowed_models 逐项核对登记库；* 跳过，其余须存在。"""
    required: list[str] = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        if str(op.get("op") or "") not in ("key.create", "key.set_allowed_models"):
            continue
        models = op.get("allowed_models")
        if not models:
            continue
        if not isinstance(models, list):
            return "allowed_models 必须是模型组名单"
        for model in models:
            item = str(model)
            if item != "*" and item not in required:
                required.append(item)
    if not required:
        return None
    if registry_conn is None:
        return "登记库不可读，无法校验可用模型"
    for model in required:
        exists = registry_conn.execute(
            "SELECT 1 FROM endpoints WHERE model_name=? LIMIT 1", (model,)
        ).fetchone()
        if exists is None:
            return f"可用模型不存在：{model}"
    return None


def validate_key_allowed_models(ops: list[Any], *, registry_db: str | None) -> str | None:
    """预览与应用前复核共用：按当前登记库核对密钥可用模型名单（* 跳过存在性）。"""
    registry_conn = None
    try:
        registry_conn = _ro(registry_db)
        return _check_key_allowed_models_exist(ops, registry_conn)
    except sqlite3.Error:
        return "登记库不可读，无法校验可用模型"
    finally:
        if registry_conn is not None:
            registry_conn.close()


def validate_v12_ops(ops: list[Any], *, registry_db: str | None, keys_db: str | None, admin_db: str | None, usage_db: str | None) -> str | None:
    """返回拒绝原因（None = 通过）。只校验跨库引用与文档纯度，形状校验在 Rust。"""
    quota_ops = []
    others = []
    for op in ops:
        if not isinstance(op, dict):
            return "变更文档的操作必须是对象"
        name = str(op.get("op") or "")
        if name.startswith("quota."):
            quota_ops.append(op)
        else:
            others.append(name)
    if quota_ops and others:
        return "配额类操作必须单独成文档，不能与配置/其它操作混在一起（审计分类为 quota）。"
    keys_conn = _ro(keys_db)
    registry_conn = _ro(registry_db)
    try:
        for op in ops:
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or "")
            if name == "model_group.upsert":
                org_ids = op.get("visible_orgs") or []
                if op.get("visibility_mode") == "selected":
                    if not isinstance(org_ids, list) or not org_ids:
                        return "visibility_mode=selected 时 visible_orgs 至少要有一个组织"
                    if keys_conn is None:
                        return "身份库不可读，无法校验可见组织"
                    for org_id in org_ids:
                        row = keys_conn.execute(
                            "SELECT enabled FROM organizations WHERE id=?", (str(org_id),)
                        ).fetchone()
                        if row is None:
                            return f"可见组织不存在：{org_id}"
                        if not bool(row["enabled"]):
                            return f"可见组织已停用：{org_id}"
                if registry_conn is not None and _table_exists(registry_conn, "endpoints"):
                    exists = registry_conn.execute(
                        "SELECT 1 FROM endpoints WHERE model_name=? LIMIT 1", (str(op.get("id") or ""),)
                    ).fetchone()
                    if exists is None:
                        return f"模型组在登记里不存在：{op.get('id')}（先登记接入点再维护模型组属性）"
            elif name in ("quota.upsert", "quota.remove"):
                kind = str(op.get("scope_kind") or "")
                scope_id = str(op.get("scope_id") or "")
                if keys_conn is None:
                    return "身份库不可读，无法校验配额对象"
                if kind == "org":
                    row = keys_conn.execute(
                        "SELECT enabled FROM organizations WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象组织不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象组织已停用：{scope_id}"
                elif kind == "key":
                    # 旧身份库未就绪时只拦密钥配额写入（缺表/缺列失败关闭），其他作用域与操作照常。
                    missing = _identity_model_missing(keys_conn)
                    if missing:
                        return (
                            "身份库缺少新身份模型表或列（缺：" + "、".join(missing)
                            + "），先运行 admin migrate --keys <path> 补齐"
                        )
                    row = keys_conn.execute(
                        "SELECT * FROM virtual_keys WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象密钥不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象密钥已停用：{scope_id}"
                    if name == "quota.upsert":
                        row_map = dict(row)
                        for field, label, table in (
                            ("project_id", "项目", "projects"),
                            ("team_id", "团队", "teams"),
                            ("user_id", "用户", "users"),
                            ("agent_id", "Agent", "agents"),
                            ("organization_id", "组织", "organizations"),
                        ):
                            ref = row_map.get(field)
                            if not ref:
                                continue
                            found = (
                                keys_conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (str(ref),)).fetchone()
                                if _table_exists(keys_conn, table)
                                else None
                            )
                            if found is None:
                                return f"密钥的上级{label}不存在：{ref}"
                elif kind == "project":
                    if not _table_exists(keys_conn, "projects"):
                        return f"配额对象项目不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM projects WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象项目不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象项目已停用：{scope_id}"
                elif kind == "team":
                    if not _table_exists(keys_conn, "teams"):
                        return f"配额对象团队不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM teams WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象团队不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象团队已停用：{scope_id}"
                elif kind == "user":
                    if not _table_exists(keys_conn, "users"):
                        return f"配额对象用户不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM users WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象用户不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象用户已停用：{scope_id}"
                elif kind == "agent":
                    if not _table_exists(keys_conn, "agents"):
                        return f"配额对象 Agent 不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM agents WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象 Agent 不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象 Agent 已停用：{scope_id}"
                elif kind == "team_member":
                    missing = _identity_model_missing(keys_conn)
                    if missing:
                        return (
                            _IDENTITY_MIGRATION_HINT + "（缺：" + "、".join(missing)
                            + "），先运行 admin migrate --keys <path> 补齐"
                        )
                    if not _TEAM_MEMBER_SCOPE_ID_RE.fullmatch(scope_id):
                        return _TEAM_MEMBER_SCOPE_ID_HINT + "：" + scope_id
                    team_id, user_id = scope_id.split(":", 1)
                    team_row = keys_conn.execute(
                        "SELECT enabled FROM teams WHERE id=?", (team_id,)
                    ).fetchone()
                    if team_row is None:
                        return f"配额对象团队不存在：{team_id}"
                    if not bool(team_row["enabled"]):
                        return f"配额对象团队已停用：{team_id}"
                    user_row = keys_conn.execute(
                        "SELECT enabled FROM users WHERE id=?", (user_id,)
                    ).fetchone()
                    if user_row is None:
                        return f"配额对象用户不存在：{user_id}"
                    if not bool(user_row["enabled"]):
                        return f"配额对象用户已停用：{user_id}"
                    member = keys_conn.execute(
                        "SELECT enabled FROM team_memberships WHERE team_id=? AND user_id=?",
                        (team_id, user_id),
                    ).fetchone()
                    if member is None:
                        return f"配额对象团队成员关系不存在：{scope_id}"
                    if not bool(member["enabled"]):
                        return f"配额对象团队成员关系已停用：{scope_id}"
                else:
                    return f"配额对象类型非法：{kind}"
                if name == "quota.upsert":
                    hierarchy = _check_quota_hierarchy(keys_conn, registry_conn, kind, scope_id, op)
                    if hierarchy:
                        return hierarchy
            elif name in ("team.upsert", "project.upsert", "org.upsert"):
                models = op.get("models")
                if models:
                    if not isinstance(models, list):
                        return "models 必须是模型组名单"
                    if registry_conn is None:
                        return "登记库不可读，无法校验组织/团队/项目可用模型"
                    for model in models:
                        exists = registry_conn.execute(
                            "SELECT 1 FROM endpoints WHERE model_name=? LIMIT 1", (str(model),)
                        ).fetchone()
                        if exists is None:
                            return f"可用模型不存在：{model}"
            elif name in ("key.create", "key.set_allowed_models"):
                problem = _check_key_allowed_models_exist([op], registry_conn)
                if problem is not None:
                    return problem
            elif name == "setting.upsert" and str(op.get("key") or "") == "mcp.policy":
                _normalized, policy_errors = validate_policy_value(str(op.get("value") or ""))
                if policy_errors:
                    return "mcp.policy 校验失败：" + "；".join(policy_errors)
            elif name == "mcp_credential.set":
                _origin, origin_error = normalize_origin_entry(str(op.get("origin") or ""))
                if origin_error:
                    return "MCP 凭证来源非法：%s" % (origin_error,)
                secret_errors = validate_credential_secret(op.get("secret"))
                if secret_errors:
                    return "；".join(secret_errors)
            elif name == "mcp_credential.remove":
                _origin, origin_error = normalize_origin_entry(str(op.get("origin") or ""))
                if origin_error:
                    return "MCP 凭证来源非法：%s" % (origin_error,)
            elif name == "setting.upsert" and str(op.get("key") or "") == "routing.policy":
                parsed = _parse_json(str(op.get("value") or ""), None)
                if isinstance(parsed, dict) and parsed.get("candidate_order"):
                    problem = candidate_order_endpoint_problem(parsed["candidate_order"], registry_conn)
                    if problem:
                        return problem
    except sqlite3.Error:
        return "跨库校验读取失败（身份库/登记库不可读），拒绝写入。"
    finally:
        if keys_conn is not None:
            keys_conn.close()
        if registry_conn is not None:
            registry_conn.close()
    return None


# ─── 路由 ─────────────────────────────────────────────────────────────────────


@router.get("/api/model-groups")
async def list_model_groups(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    groups = read_model_groups(main.REGISTRY_DB)
    orgs = []
    conn = _ro(main.KEYS_DB)
    if conn is not None:
        try:
            if _table_exists(conn, "organizations"):
                cols = {row[1] for row in conn.execute("PRAGMA table_info(organizations)").fetchall()}
                name_expr = "name" if "name" in cols else "NULL"
                orgs = [
                    {"id": str(row["id"]), "name": row["name"], "enabled": bool(row["enabled"])}
                    for row in conn.execute(
                        f"SELECT id, enabled, {name_expr} AS name FROM organizations ORDER BY id"
                    ).fetchall()
                ]
        except sqlite3.Error:
            orgs = []
        finally:
            conn.close()
    return JSONResponse({"sampled_at": _now_iso(), "model_groups": groups, "organizations": orgs})


_CATALOG_PRICE_NOTE = (
    "当前未定义对外公开价格口径，不暴露成本价、价格表与加价规则；"
    "public_price 恒为 null，对外单价口径确定后再补充。"
)


def _online_models(registry_db: str | None) -> set[str]:
    """至少有一个启用且服务商启用的 chat 接入点的模型组视为上线；库不可读按无上线模型（失败关闭）。"""
    conn = _ro(registry_db)
    if conn is None:
        return set()
    try:
        if not _table_exists(conn, "endpoints"):
            return set()
        cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(endpoints)").fetchall()}
        if "model_name" not in cols:
            return set()
        clauses: list[str] = []
        if "enabled" in cols:
            clauses.append("COALESCE(d.enabled, 0) = 1")
        if "model_kind" in cols:
            clauses.append("COALESCE(d.model_kind, 'chat') = 'chat'")
        join = ""
        if "provider_id" in cols and _table_exists(conn, "providers"):
            pcols = {str(row[1]) for row in conn.execute("PRAGMA table_info(providers)").fetchall()}
            if "id" in pcols:
                join = " LEFT JOIN providers p ON p.id = d.provider_id"
                if "enabled" in pcols:
                    clauses.append("COALESCE(p.enabled, 1) = 1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return {
            str(row[0])
            for row in conn.execute(
                f"SELECT DISTINCT d.model_name FROM endpoints d{join}{where}"
            ).fetchall()
            if row[0]
        }
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def _catalog_visible_group(group: dict[str, Any], scope: dict[str, Any]) -> bool:
    """门户模型目录可见性：必须已发布；不受限内部角色看全部已发布；受限角色按组织绑定裁剪。"""
    if not group.get("published"):
        return False
    if scope.get("unrestricted"):
        return True
    if scope.get("invalid"):
        return False
    if group.get("visibility_mode") == "selected":
        org_ids = [str(item) for item in (scope.get("org_ids") or ([scope.get("org_id")] if scope.get("org_id") else [])) if item]
        visible = {str(org) for org in (group.get("visible_orgs") or [])}
        return any(org in visible for org in org_ids)
    return True


def catalog_model_payload(group: dict[str, Any], online_models: set[str]) -> dict[str, Any]:
    """门户模型目录对外字段白名单：不返回成本价、价格表、加价规则、接入点/路由/凭证信息。"""
    model_id = str(group.get("id") or "")
    online = model_id in online_models
    context_window = group.get("default_context_window")
    max_output_tokens = group.get("default_max_output_tokens")
    return {
        "id": model_id,
        "display_name": group.get("display_name") or model_id,
        "description": group.get("description") or "",
        "default_context_window": context_window,
        "default_max_output_tokens": max_output_tokens,
        "status": "online" if online else "offline",
        # 现阶段不做加价引擎，也没有对外公开价格口径；不拿成本价冒充对外单价。
        "public_price": None,
        "metadata": {
            "online": online,
            "published": True,
            "context_window": context_window,
            "max_output_tokens": max_output_tokens,
        },
    }


def _catalog_scope_or_raise(main: Any, ctx: dict[str, Any]) -> dict[str, Any]:
    from server.auth import bindings

    role = main._role_of(ctx.get("account_id"))
    bound = False
    if role in bindings.BOUND_ROLES:
        try:
            bound = bindings.bound_ok(main, ctx.get("account_id"))
        except Exception:
            bound = False
    decision = main.evaluate(role, "catalog.read", bound=bound)
    if not decision.allowed:
        raise QueryRejected(
            403,
            {
                "error": "forbidden",
                "action": "catalog.read",
                "reason": decision.reason,
                "message": "当前账号无权查看模型目录。",
            },
        )
    scope = bindings.scope_for_ctx(main, ctx)
    if not scope.get("unrestricted") and scope.get("invalid"):
        raise QueryRejected(
            403,
            {
                "error": "forbidden",
                "action": "catalog.read",
                "reason": "no_binding",
                "message": "当前账号没有有效的组织绑定，无权查看模型目录。",
            },
        )
    return scope


def _catalog_registry_or_raise(main: Any) -> None:
    if not main.REGISTRY_DB or not Path(main.REGISTRY_DB).exists():
        raise QueryRejected(503, {"error": "registry_not_configured"})
    conn = None
    try:
        conn = _ro(main.REGISTRY_DB)
        if conn is None:
            raise QueryRejected(503, {"error": "registry_not_configured"})
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.Error:
        raise QueryRejected(503, {"error": "registry_unreadable"}) from None
    finally:
        if conn is not None:
            conn.close()


def query_catalog_models(main: Any, ctx: dict[str, Any], *, model_id: str | None = None) -> dict[str, Any]:
    """门户只读模型目录共用查询：路由与对话工具共用权限、组织范围与字段白名单。

    model_id 给定时只返回该模型；未发布、跨组织或不存在一律返回空列表，不泄露存在性。
    """
    scope = _catalog_scope_or_raise(main, ctx)
    _catalog_registry_or_raise(main)
    groups = read_model_groups(main.REGISTRY_DB)
    online = _online_models(main.REGISTRY_DB)
    models = [
        catalog_model_payload(group, online)
        for group in groups
        if _catalog_visible_group(group, scope or {})
        and (model_id is None or str(group.get("id") or "") == model_id)
    ]
    return {
        "sampled_at": _now_iso(),
        "pricing_note": _CATALOG_PRICE_NOTE,
        "models": models,
    }


@router.get("/api/catalog/models")
async def catalog_models(request: Request) -> JSONResponse:
    """门户只读模型目录（M10.5）：仅已发布且对调用者可见的模型，不含成本价/路由/凭证。

    权限动作 catalog.read：不受限内部角色看全部已发布模型；绑定组织角色只看
    visibility_mode=all 或 model_group_visibility 含绑定组织的模型组；无绑定 403。
    """
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = query_catalog_models(main, ctx)
    except QueryRejected as exc:
        return JSONResponse(exc.body, status_code=exc.status_code)
    return JSONResponse(body)


@router.get("/api/catalog/models/{model_id}")
async def catalog_model_detail(request: Request, model_id: str) -> JSONResponse:
    """门户只读单个模型（M10.5）：未发布、跨组织或不存在一律 404，不泄露存在性。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = query_catalog_models(main, ctx, model_id=model_id)
    except QueryRejected as exc:
        return JSONResponse(exc.body, status_code=exc.status_code)
    if not body["models"]:
        return JSONResponse({"error": "catalog_model_not_found", "detail": "找不到这个模型。"}, status_code=404)
    return JSONResponse(
        {
            "sampled_at": body["sampled_at"],
            "pricing_note": body["pricing_note"],
            "model": body["models"][0],
        }
    )


def filter_quotas_for_scope(main: Any, ctx: dict[str, Any], policies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按当前会话的数据范围裁剪配额策略；无法证明归属的作用域一律隐藏（失败关闭）。

    #485：团队成员预算先要求身份模型就绪（缺表或缺列失败关闭，根账号也不例外），再按所属团队的
    绑定组织范围裁剪（不按所在/管理团队或项目范围二次收紧）。
    """
    try:
        scope = main.bindings_module.scope_for_ctx(main, ctx)
    except Exception:
        return []
    unrestricted = bool(scope.get("unrestricted"))
    org_ids: list[str] = []
    allowed_projects: set[str] | None = None
    if not unrestricted:
        if scope.get("invalid"):
            return []
        org_ids = [str(item) for item in (scope.get("org_ids") or ([scope.get("org_id")] if scope.get("org_id") else [])) if item]
        if not org_ids:
            return []
        projects = scope.get("projects")
        allowed_projects = None if projects is None else {str(item) for item in projects}
    try:
        conn = _ro(main.KEYS_DB)
    except Exception:
        conn = None
    if conn is None:
        if unrestricted:
            return [policy for policy in policies if str(policy.get("scope_kind") or "") != "team_member"]
        return []
    team_member_ready = not _identity_model_missing(conn)
    if unrestricted:
        return [
            policy for policy in policies
            if team_member_ready or str(policy.get("scope_kind") or "") != "team_member"
        ]

    def has_tables(*names: str) -> bool:
        return all(_table_exists(conn, name) for name in names)

    def table_columns(name: str) -> set[str]:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({name})").fetchall()}

    try:
        visible: list[dict[str, Any]] = []
        for policy in policies:
            kind = str(policy.get("scope_kind") or "")
            sid = str(policy.get("scope_id") or "")
            ok = False
            try:
                if kind == "org":
                    ok = sid in org_ids
                elif kind == "team":
                    if has_tables("teams"):
                        row = conn.execute("SELECT organization_id FROM teams WHERE id=?", (sid,)).fetchone()
                        ok = bool(row and str(row[0]) in org_ids)
                elif kind == "team_member":
                    team_id = sid.split(":", 1)[0] if ":" in sid else ""
                    if team_member_ready and team_id and has_tables("teams"):
                        row = conn.execute("SELECT organization_id FROM teams WHERE id=?", (team_id,)).fetchone()
                        ok = bool(row and str(row[0]) in org_ids)
                elif kind == "project":
                    if allowed_projects is not None and sid not in allowed_projects:
                        ok = False
                    elif has_tables("projects", "teams"):
                        row = conn.execute(
                            "SELECT t.organization_id FROM projects p JOIN teams t ON t.id = p.team_id WHERE p.id=?",
                            (sid,),
                        ).fetchone()
                        ok = bool(row and str(row[0]) in org_ids)
                elif kind == "user":
                    if has_tables("organization_memberships"):
                        placeholders = ",".join("?" for _ in org_ids)
                        row = conn.execute(
                            f"SELECT 1 FROM organization_memberships WHERE user_id=? AND enabled=1 AND organization_id IN ({placeholders}) LIMIT 1",
                            (sid, *org_ids),
                        ).fetchone()
                        ok = row is not None
                elif kind == "key":
                    # #143 K5：key 作用域策略行与 /api/keys 可见密钥同集合
                    # （组织绑定 + 项目范围 + 管理团队；无绑定/无法证明归属失败关闭）。
                    if has_tables("virtual_keys"):
                        cols = table_columns("virtual_keys")
                        fields = ["v.id"]
                        for name in ("organization_id", "team_id", "project_id", "default_project_id"):
                            if name in cols:
                                fields.append(f"v.{name}")
                        join = ""
                        if "team_id" in cols and has_tables("teams"):
                            join = " LEFT JOIN teams t ON t.id = v.team_id"
                            if "organization_id" in cols:
                                fields.append("COALESCE(v.organization_id, t.organization_id) AS org_id")
                            else:
                                fields.append("t.organization_id AS org_id")
                        elif "organization_id" in cols:
                            fields.append("v.organization_id AS org_id")
                        row = conn.execute(
                            f"SELECT {', '.join(fields)} FROM virtual_keys v{join} WHERE v.id=?",
                            (sid,),
                        ).fetchone()
                        if row is not None:
                            from server.usage.key_query import key_row_visible

                            ok = key_row_visible(main, scope, dict(row))
                elif kind == "agent":
                    if has_tables("virtual_keys") and "agent_id" in table_columns("virtual_keys"):
                        cols = table_columns("virtual_keys")
                        join = ""
                        org_expr = "NULL"
                        if "organization_id" in cols:
                            org_expr = "v.organization_id"
                        if "team_id" in cols and has_tables("teams"):
                            join = " LEFT JOIN teams t ON t.id = v.team_id"
                            org_expr = "COALESCE(v.organization_id, t.organization_id)" if "organization_id" in cols else "t.organization_id"
                        row = conn.execute(
                            f"SELECT 1 FROM virtual_keys v{join} WHERE v.agent_id=? AND {org_expr} IN ({','.join('?' for _ in org_ids)}) LIMIT 1",
                            (sid, *org_ids),
                        ).fetchone()
                        ok = row is not None
            except sqlite3.Error:
                ok = False
            if ok:
                visible.append(policy)
        return visible
    finally:
        conn.close()


@router.get("/api/quotas")
async def list_quotas(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    status = read_quotas_status(main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB)
    policies = filter_quotas_for_scope(main, ctx, status["policies"])
    note = (
        "配额计数为进程内近似值，结算以用量事件为准；金额消耗按管理库最新价格近似估算；"
        "预计耗尽时间按当前周期已用速率与剩余额度估算（无上限 / 零用量 / period=total 时为 null）。"
    )
    migration_note = team_member_migration_note(main.KEYS_DB)
    if migration_note:
        note += migration_note
    return JSONResponse(
        {
            "sampled_at": _now_iso(),
            "policies": policies,
            "note": note,
            "read_status": status["status"],
            "read_reason": status["reason"],
            "read_reason_text": status["reason_text"],
        }
    )


@router.post("/api/quotas/sync-spend")
async def sync_quota_spend(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.GATEWAY_ADMIN_TOKEN:
        return JSONResponse({"error": "admin_token_not_configured"}, status_code=503)
    policies = read_quotas(main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB)
    entries = [
        {
            "scope_kind": item["scope_kind"],
            "scope_id": item["scope_id"],
            "period": item.get("period") or "month",
            "spent_micros": int(item["usage"]["spent_micros"]),
        }
        for item in policies
    ]
    try:
        async with main._gateway_client() as client:
            res = await client.post(
                f"{main.GATEWAY_BASE_URL}/admin/quota-spend",
                headers={"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}"},
                json={"entries": entries},
            )
    except httpx.HTTPError as exc:
        return JSONResponse(
            {"error": "gateway_unreachable", "detail": type(exc).__name__}, status_code=502
        )
    if res.status_code == 401:
        return JSONResponse({"error": "gateway_auth_failed"}, status_code=503)
    if res.status_code >= 400:
        return JSONResponse({"error": "gateway_rejected", "status": res.status_code}, status_code=502)
    return JSONResponse({"synced": len(entries), "policies": policies})


@router.get("/api/mcp-policy")
async def mcp_policy(request: Request) -> JSONResponse:
    """MCP 桥接治理只读接口：当前策略、默认值与凭证元数据（永不返回明文/密文）。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    return JSONResponse({"sampled_at": _now_iso(), **mcp_policy_payload(main.REGISTRY_DB)})


@router.get("/api/routing-policy")
async def routing_policy(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    return JSONResponse({"sampled_at": _now_iso(), **routing_policy_payload(main.REGISTRY_DB)})


PREVIEW_REASON_TEXT = {
    "selected": "已命中接入点",
    "model_not_registered": "模型不在已加载快照中",
    "no_loaded_endpoints": "模型组存在但已加载快照中没有可用接入点",
    "registry_not_configured": "网关未加载登记库快照",
    "model_not_visible": "模型对当前组织不可见或未发布",
    "model_not_allowed_for_key": "密钥不允许使用该模型",
    "no_compatible_endpoint": "已加载接入点均不支持该入口协议",
    "failover_disabled": "故障转移已关闭，首选接入点不可用",
    "all_circuits_open": "候选接入点熔断已打开",
    "circuit_open": "熔断已打开",
    "entry_format_mismatch": "接入点协议与入口协议不匹配",
    "cross_provider_disabled": "跨服务商已关闭，该接入点不在当前服务商候选内",
}


def preview_reason_text(code: Any) -> str | None:
    return PREVIEW_REASON_TEXT.get(code) if isinstance(code, str) else None


def _preview_snapshot(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    in_sync = bool(data.get("in_sync"))
    changed = data.get("changed_categories")
    return {
        "loaded_at": data.get("loaded_at"),
        "in_sync": in_sync,
        "needs_reload": not in_sync,
        "changed_categories": list(changed) if isinstance(changed, list) else [],
        "db_error_text": data.get("db_error_text"),
    }


async def preview_route_shared(body: Any) -> tuple[int, dict[str, Any]]:
    """页面预演接口与对话工具共用：校验、密钥归属解析、查快照、调网关预演并补中文口径。"""
    main = _main()
    if not main.GATEWAY_ADMIN_TOKEN:
        return 503, {"error": "admin_token_not_configured"}
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"].strip():
        return 422, {"error": "invalid_parameters", "detail": "model 必填"}
    payload = {
        "model": body["model"],
        "entry_format": body.get("entry_format") or "anthropic_messages",
        "org_id": body.get("org_id"),
        "key_allowed_models": body.get("key_allowed_models"),
    }
    key_id = body.get("key_id")
    if isinstance(key_id, str) and key_id:
        conn = _ro(main.KEYS_DB)
        if conn is not None:
            try:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()}
                allowed_expr = "k.allowed_models" if "allowed_models" in columns else "NULL"
                row = conn.execute(
                    "SELECT k.id, {expr} AS allowed_models, "
                    "COALESCE(k.organization_id, t.organization_id) AS org_id FROM virtual_keys k "
                    "LEFT JOIN teams t ON t.id = k.team_id WHERE k.id = ?".format(expr=allowed_expr),
                    (key_id,),
                ).fetchone()
                if row is None:
                    return 404, {"error": "key_not_found", "detail": key_id}
                payload["org_id"] = payload.get("org_id") or (row["org_id"] if row else None)
                payload["key_allowed_models"] = payload.get("key_allowed_models") or (
                    row["allowed_models"] if row else None
                )
            except sqlite3.Error:
                pass
            finally:
                conn.close()
    if payload.get("org_id") is not None:
        payload["org_id"] = str(payload["org_id"])
    if payload.get("key_allowed_models") is not None:
        payload["key_allowed_models"] = str(payload["key_allowed_models"])
    if payload.get("org_id") is None:
        payload.pop("org_id", None)
    if payload.get("key_allowed_models") is None:
        payload.pop("key_allowed_models", None)
    if payload["entry_format"] not in ("anthropic_messages", "openai_chat", "openai_responses"):
        return 422, {"error": "invalid_entry_format"}
    headers = {"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}"}
    try:
        async with main._gateway_client(timeout=10.0) as client:
            snapshot = None
            try:
                snap_res = await client.get(
                    f"{main.GATEWAY_BASE_URL}/admin/snapshot", headers=headers
                )
                if snap_res.status_code == 200:
                    snapshot = _preview_snapshot(snap_res.json())
            except (httpx.HTTPError, ValueError):
                snapshot = None
            res = await client.post(
                f"{main.GATEWAY_BASE_URL}/admin/route-preview",
                headers=headers,
                json=payload,
            )
    except httpx.HTTPError as exc:
        return 502, {"error": "gateway_unreachable", "detail": type(exc).__name__}
    if res.status_code == 401:
        return 503, {"error": "gateway_auth_failed"}
    try:
        data = res.json()
    except ValueError:
        data = {}
    if res.status_code >= 400:
        return (502 if res.status_code >= 500 else res.status_code), {
            "error": "gateway_rejected",
            "detail": data.get("error") if isinstance(data, dict) else None,
        }
    data = data if isinstance(data, dict) else {}
    projected = dict(data)
    projected["reason_text"] = preview_reason_text(data.get("reason"))
    projected["candidates"] = [
        {**item, "blocked_reason_text": preview_reason_text(item.get("blocked_reason"))}
        for item in (data.get("candidates") or [])
        if isinstance(item, dict)
    ]
    projected["snapshot"] = snapshot
    return 200, projected


@router.post("/api/routes/preview")
async def route_preview(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.GATEWAY_ADMIN_TOKEN:
        return JSONResponse({"error": "admin_token_not_configured"}, status_code=503)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    status, payload = await preview_route_shared(body)
    return JSONResponse(payload, status_code=status)


def query_denied_requests(
    main: Any,
    ctx: dict[str, Any],
    *,
    status_code: int | None = None,
    reason: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """被拒请求共用查询（M9.3）：路由与对话工具共用逐角色鉴权、组织范围与字段白名单。

    - platform_admin / ops / internal_readonly（不受限）看全部行：ops 按 US-SEC-03 场景 4
      保留查看全部，audit.read 的「配置类」过滤只用于变更记录，不在此处收窄。
    - cost_admin（价格与配额类）：只看 quota_exceeded / rate_limited，且在 SQL 里先过滤再 LIMIT。
    - 绑定组织角色（矩阵给出「本组织相关」）：rejected_requests 有 organization_id 列时只返回
      绑定组织且非空的记录；旧库没有该列时无法证明归属，返回空列表（失败关闭，不泄露全部行）。
    - 其余角色（org_member / internal_member / machine / 无角色）按矩阵 403。
    """
    from server.auth import bindings

    role = main._role_of(ctx.get("account_id"))
    bound = False
    if role in bindings.BOUND_ROLES:
        try:
            bound = bindings.bound_ok(main, ctx.get("account_id"))
        except Exception:
            bound = False
    decision = main.evaluate(role, "audit.read", bound=bound)
    if not decision.allowed:
        raise QueryRejected(
            403,
            {
                "error": "forbidden",
                "action": "audit.read",
                "reason": decision.reason,
                "message": "当前账号无权查看被拒请求。",
            },
        )
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0 or limit > 500:
        raise QueryRejected(422, {"error": "invalid_parameters", "detail": "limit 必须在 1–500"})
    if status_code is not None and status_code not in (401, 413, 415, 429):
        raise QueryRejected(422, {"error": "invalid_parameters", "detail": "status_code 只能是 401/413/415/429"})

    restricted = decision.scope == "org"
    org_ids: list[str] = []
    if restricted:
        scope = bindings.scope_for_ctx(main, ctx)
        if scope.get("unrestricted"):
            restricted = False
        elif scope.get("invalid"):
            raise QueryRejected(
                403,
                {
                    "error": "forbidden",
                    "action": "audit.read",
                    "reason": "no_binding",
                    "message": "当前账号没有有效的组织绑定，无权查看被拒请求。",
                },
            )
        else:
            org_ids = [
                str(item)
                for item in (scope.get("org_ids") or ([scope.get("org_id")] if scope.get("org_id") else []))
                if item
            ]
    try:
        conn = _ro(main.USAGE_DB)
    except sqlite3.Error:
        raise QueryRejected(503, {"error": "denied_requests_unreadable"}) from None
    if conn is None:
        raise QueryRejected(503, {"error": "usage_store_not_configured"})
    try:
        if not _table_exists(conn, "rejected_requests"):
            raise QueryRejected(
                503,
                {
                    "error": "denied_requests_not_ready",
                    "detail": "用量库还没有 rejected_requests 表，先运行 admin migrate --usage <path> 补齐",
                },
            )
        table_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(rejected_requests)").fetchall()
        }
        has_org_column = "organization_id" in table_columns
        if restricted and not has_org_column:
            # 旧库没有 organization_id 列：无法证明哪条属于绑定组织，失败关闭返回空列表
            return {"sampled_at": _now_iso(), "rejected": []}
        if restricted and not org_ids:
            return {"sampled_at": _now_iso(), "rejected": []}
        columns = "id, ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail"
        columns += ", organization_id" if has_org_column else ", NULL AS organization_id"
        clauses = []
        args: list[Any] = []
        if status_code is not None:
            clauses.append("status_code = ?")
            args.append(int(status_code))
        if reason:
            clauses.append("reason = ?")
            args.append(str(reason)[:64])
        if decision.audit_filter == "price_quota":
            # 成本管理员（价格与配额类）只看配额/限流相关被拒原因；在 LIMIT 之前过滤
            clauses.append("reason IN ('quota_exceeded', 'rate_limited')")
        if restricted:
            placeholders = ",".join("?" for _ in org_ids)
            clauses.append(
                f"organization_id IS NOT NULL AND organization_id != '' AND organization_id IN ({placeholders})"
            )
            args.extend(org_ids)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = [
            dict(row)
            for row in conn.execute(
                f"SELECT {columns} FROM rejected_requests{where} ORDER BY id DESC LIMIT ?",
                (*args, int(limit)),
            ).fetchall()
        ]
    except sqlite3.Error:
        raise QueryRejected(503, {"error": "denied_requests_unreadable"}) from None
    finally:
        conn.close()
    return {"sampled_at": _now_iso(), "rejected": rows}


@router.get("/api/denied-requests")
async def denied_requests(request: Request, status_code: int | None = None, reason: str | None = None, limit: int = 100):
    """被拒请求（M9.3）：逐角色按 permissions.evaluate(role, "audit.read", bound) 鉴权。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = query_denied_requests(main, ctx, status_code=status_code, reason=reason, limit=limit)
    except QueryRejected as exc:
        return JSONResponse(exc.body, status_code=exc.status_code)
    return JSONResponse(body)
