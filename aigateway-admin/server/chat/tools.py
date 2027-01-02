"""对话工具声明表与只读工具（M12.2 WP01）。

一份声明同时生成模型侧 schema 与分发：新增工具只改 DECLARATIONS 一处。
读工具不写配置、不发写请求；查询类工具可按对应只读权限触发上游查询并按既有观测口径写快照。
输出按字段白名单裁剪，密钥只有脱敏前缀，凭证只有变量名。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from server.pricing import service as pricing_service
from server.pricing import drafts as pricing_drafts_service
from server.subscriptions import service as subscription_service
from server.usage.health import normalize_gateway_health as _normalize_usage_health


from server.core.db import (
    admin_handle as _admin,
    readonly_connect as _ro,
)
from server.core.key_status import KEY_STATUSES
from server.usage.key_query import (
    KeyListError,
    attach_key_status,
    key_type_of,
    missing_identity_model,
    query_keys,
    status_optional_select,
)
from server.usage.team_query import (
    TeamQueryError,
    get_team_detail as _query_team_detail,
    list_teams as _query_teams_list,
)


def _gateway_json(method: str, path: str) -> tuple[object | None, str | None]:
    """调网关管理接口；返回 (body, error)。读用 GET，连通性测试用 POST。"""
    main = _admin()
    if not main.GATEWAY_ADMIN_TOKEN:
        return None, "管理面没有配网关管理令牌"
    headers = {"Authorization": "Bearer " + main.GATEWAY_ADMIN_TOKEN}
    try:
        with httpx.Client(timeout=8, trust_env=False) as client:
            resp = client.request(method, main.GATEWAY_BASE_URL + path, headers=headers)
    except httpx.HTTPError:
        return None, "网关不可达"
    if resp.status_code >= 400:
        return None, "网关返回 %d" % resp.status_code
    try:
        return resp.json(), None
    except ValueError:
        return None, "网关返回的不是 JSON"


STATUS_TEXT = {
    "active": "启用中",
    "revoked": "已吊销",
    "blocked": "已封禁",
    "expiry_invalid": "到期时间无效",
    "expired": "已过期",
    "service_account_invalid": "服务账号归属异常",
    "key_owner_missing": "缺少归属",
    "team_missing": "团队缺失",
    "project_missing": "项目缺失",
    "project_team_mismatch": "项目与团队不一致",
    "agent_missing": "Agent 缺失",
    "organization_team_mismatch": "组织与团队不一致",
    "org_missing": "组织缺失",
    "organization_kind_invalid": "组织类型不受支持",
    "tenant_mismatch": "租户不一致",
    "user_missing": "用户缺失",
    "user_disabled": "用户已停用",
    "org_member_missing": "非组织成员",
    "org_member_disabled": "组织成员关系已停用",
    "team_member_missing": "非团队成员",
    "team_member_disabled": "团队成员关系已停用",
    "team_disabled": "团队已停用",
    "project_disabled": "项目已停用",
    "agent_disabled": "Agent 已停用或已隔离",
    "org_disabled": "组织已停用",
}


# ─── 网关侧读工具 ──────────────────────────────────────────────────────────


def tool_gateway_status(args: dict) -> dict:
    """存活、版本、构建提交号、启动时间、运行时长，以及快照两侧是否一致（M0.1 / M0.2 / M8.3）。"""
    version, err = _gateway_json("GET", "/admin/version")
    if err:
        return {"ok": False, "error": err}
    version = version if isinstance(version, dict) else {}
    snapshot, snap_err = _gateway_json("GET", "/admin/snapshot")
    out = {
        "ok": True,
        "version": version.get("version"),
        "build_commit": version.get("build_commit"),
        "started_at": version.get("started_at"),
        "uptime_seconds": version.get("uptime_seconds"),
    }
    if snap_err:
        out["snapshot"] = {"available": False, "reason": snap_err}
    else:
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        changed_categories = snapshot.get("changed_categories")
        if (
            bool(snapshot.get("in_sync"))
            or snapshot.get("db_error")
            or not isinstance(changed_categories, list)
        ):
            changed_categories = []
        out["snapshot"] = {
            "available": True,
            "in_sync": bool(snapshot.get("in_sync")),
            "needs_reload": not bool(snapshot.get("in_sync")),
            "loaded": {
                "endpoints": snapshot.get("endpoint_count"),
                "content_hash": snapshot.get("content_hash"),
                "loaded_at": snapshot.get("loaded_at"),
            },
            "database": {
                "endpoints": snapshot.get("db_endpoint_count"),
                "content_hash": snapshot.get("db_content_hash"),
                "sampled_at": snapshot.get("db_sampled_at"),
            },
            "database_error": snapshot.get("db_error"),
            "changed_categories": list(changed_categories),
        }
    return out


def tool_runtime_config(args: dict) -> dict:
    """网关读取的配置项，只报名字与「已配置 / 未配置」，永不返回值（M0.5）。"""
    body, err = _gateway_json("GET", "/admin/config")
    if err:
        return {"ok": False, "error": err}
    items = (body or {}).get("items") if isinstance(body, dict) else None
    rows = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "name": item.get("name"),
                "configured": bool(item.get("configured")),
                "required": bool(item.get("required")),
                "secret": bool(item.get("secret")),
            }
        )
    missing = [row["name"] for row in rows if row["required"] and not row["configured"]]
    return {"ok": True, "items": rows, "missing_required": missing}


def tool_schema_status(args: dict) -> dict:
    """登记库、密钥库、用量库是否齐形状、缺什么、最近一次迁移时间（M0.4 / M13.1）。"""
    body, err = _gateway_json("GET", "/admin/schema")
    if err:
        return {"ok": False, "error": err}
    body = body if isinstance(body, dict) else {}
    stores = []
    for key, label in (("registry", "登记库"), ("keys", "密钥库"), ("usage", "用量库")):
        store = body.get(key)
        if not isinstance(store, dict):
            continue
        seen = store.get("gateway_sees")
        stores.append(
            {
                "store": label,
                "compatible": bool(store.get("compatible")),
                "missing": store.get("missing") or [],
                "last_migration_at": store.get("last_migration_at"),
                "gateway_sees": seen if isinstance(seen, dict) else None,
            }
        )
    return {
        "ok": True,
        "stores": stores,
        "migration_note": "迁移只在命令行执行：admin migrate --registry … --keys … --usage …",
    }


def tool_routes_for_model(args: dict) -> dict:
    """网关已加载的选路顺序；不给模型名时给出全部模型组（M3.1）。"""
    body, err = _gateway_json("GET", "/admin/routes")
    if err:
        return {"ok": False, "error": err}
    body = body if isinstance(body, dict) else {}
    groups = body.get("groups")
    wanted = str(args.get("model") or "").strip()
    picked = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        if wanted and group.get("model") != wanted:
            continue
        picked.append(
            {
                "model": group.get("model"),
                "endpoints": [
                    {
                        "id": item.get("id"),
                        "provider_id": item.get("provider_id"),
                        "upstream_model": item.get("upstream_model"),
                        "priority": item.get("priority"),
                        "native_format": item.get("native_format"),
                    }
                    for item in (group.get("endpoints") or [])
                    if isinstance(item, dict)
                ],
            }
        )
    if wanted and not picked:
        return {"ok": False, "error": "网关还没加载这个模型：" + wanted + "（改库后要重载）"}
    return {
        "ok": True,
        "loaded_at": body.get("loaded_at"),
        "content_hash": body.get("content_hash"),
        "groups": picked,
    }


def tool_preview_route(args: dict) -> dict:
    """只读选路预演：与页面 /api/routes/preview 共用校验、网关调用与中文口径。"""
    from server.system import catalog_governance

    source = args if isinstance(args, dict) else {}
    payload = {
        key: source[key]
        for key in ("model", "org_id", "entry_format", "key_id")
        if key in source and source[key] is not None
    }
    try:
        status, body = asyncio.run(catalog_governance.preview_route_shared(payload))
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "选路预演暂时不可用，请稍后再试"}
    if status != 200 or not isinstance(body, dict):
        error = body.get("error") if isinstance(body, dict) else None
        detail = body.get("detail") if isinstance(body, dict) else None
        if error == "invalid_parameters":
            if detail == "model 必填":
                message = "模型（model）必填"
            else:
                message = "参数不合法：" + str(detail or "请检查模型与参数")
        elif error == "invalid_entry_format":
            message = "入口协议不合法：只能是 anthropic_messages / openai_chat / openai_responses"
        elif error == "key_not_found":
            message = "找不到这个密钥：" + str(detail or "")
        elif error == "admin_token_not_configured":
            message = "管理面没有配网关管理令牌"
        elif error == "gateway_unreachable":
            message = "网关不可达"
        elif error == "gateway_auth_failed":
            message = "网关管理令牌错误（管理面与网关不一致）"
        elif error == "gateway_rejected":
            message = "网关拒绝了预演请求：" + str(detail or "")
        else:
            message = "选路预演失败：" + str(error or status)
        return {"ok": False, "error": message}
    result = dict(body)
    result["ok"] = True
    result["note"] = "基于网关已加载快照；只读，不发真实请求。"
    return result


def tool_probe_endpoint(args: dict) -> dict:
    """对指定接入点发一个最小的真实请求，回报可达与否和上游状态码；不写熔断状态（M2.4）。"""
    endpoint_id = str(args.get("endpoint_id") or "").strip()
    if not endpoint_id:
        return {"ok": False, "error": "要给一个接入点编号"}
    body, err = _gateway_json("POST", "/admin/endpoints/" + endpoint_id + "/probe")
    if err:
        return {"ok": False, "error": err}
    body = body if isinstance(body, dict) else {}
    return {
        "ok": True,
        "endpoint_id": endpoint_id,
        "reachable": bool(body.get("reachable")),
        "status": body.get("status"),
        "detail": body.get("detail") or body.get("error"),
        "note": "发的是一个最小的真实请求（非流式）；reachable 只表示对端有回应，status 是上游状态码，2xx 才算真能用；不写熔断状态",
    }


def tool_provider_model_diff(args: dict) -> dict:
    """M2.5：已有接入方的上游模型清单与本地线路差异（只读，不写库）。"""
    from server.system import model_sync

    provider_id = str(args.get("provider_id") or "").strip()
    if not provider_id:
        return {"ok": False, "error": "要给一个接入方编号"}
    main = _admin()
    status, body = model_sync.detect_for_provider(
        provider_id,
        registry_db=main.REGISTRY_DB,
        gateway_base_url=main.GATEWAY_BASE_URL,
        admin_token=main.GATEWAY_ADMIN_TOKEN,
    )
    if status != 200 or not body.get("ok"):
        code = str(body.get("error") or "unknown")
        if code == "models_http_error":
            message = "模型列表接口返回 HTTP %s" % body.get("status")
        else:
            message = model_sync.ERROR_TEXT.get(code) or code
        return {"ok": False, "error": message, "code": code}
    out = dict(body)
    out["remote_models"] = [item for item in out.get("remote_models", []) if isinstance(item, dict)][:100]
    return out


# ─── 身份库、登记库与用量库读工具 ──────────────────────────────────────────


def _keys_store() -> str:
    return _admin().KEYS_DB or ""


def tool_list_organizations(args: dict, ctx: dict | None = None) -> dict:
    """组织目录：类型、启停、成员/密钥/团队/项目计数、近 30 天调用量与配额状态（按数据范围裁剪）。"""
    main = _admin()
    if not isinstance(ctx, dict) or not ctx.get("account_id"):
        return {"ok": False, "error": "缺少会话上下文，无法读取组织目录"}
    if not _keys_store() or not Path(_keys_store()).exists():
        return {"ok": False, "error": "管理面没有接身份库"}
    from server.usage import org_views

    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        rows = org_views.build_org_directory(main, scope)
    except org_views.OrgViewError as exc:
        if exc.code == "identity_model_not_ready":
            return {
                "ok": False,
                "error": exc.detail or "身份库缺少新身份模型表或列，请运行迁移 admin migrate --keys <path> 补齐",
            }
        if exc.code == "keys_store_not_configured":
            return {"ok": False, "error": "管理面没有接身份库"}
        return {"ok": False, "error": "身份库读不了（%s）" % (exc.detail or exc.code)}
    items = [org_views.chat_directory_item(row) for row in rows][:200]
    return {"ok": True, "organizations": items, "total": len(items)}


def tool_organization_detail(args: dict, ctx: dict | None = None) -> dict:
    """单个组织全貌：组织信息（旧库缺 models 列时带 models_status）、成员/团队/项目/密钥概览、
    近 30 天调用量、近 7 天趋势（trend_7d）与配额余量；不含联系人、时间线与密钥凭据。

    不存在、跨组织、无绑定统一返回同一句可读提示，不泄露存在性。按 scope_for_ctx / can_see_org 裁剪。
    """
    main = _admin()
    if not isinstance(ctx, dict) or not ctx.get("account_id"):
        return {"ok": False, "error": "缺少会话上下文，无法读取组织详情"}
    org_id = str((args or {}).get("id") or "").strip()
    if not org_id:
        return {"ok": False, "error": "缺少参数 id：请提供组织编号"}
    if not _keys_store() or not Path(_keys_store()).exists():
        return {"ok": False, "error": "管理面没有接身份库"}
    from server.usage import org_views

    scope = main.bindings_module.scope_for_ctx(main, ctx)
    not_found = {"ok": False, "error": "未找到该组织，或当前账号无权查看"}
    if not scope.get("unrestricted") and not main.bindings_module.can_see_org(scope, org_id):
        return not_found
    try:
        detail = org_views.build_org_detail(main, scope, org_id)
    except org_views.OrgViewError as exc:
        if exc.code == "identity_model_not_ready":
            return {
                "ok": False,
                "error": exc.detail or "身份库缺少新身份模型表或列，请运行迁移 admin migrate --keys <path> 补齐",
            }
        if exc.code == "keys_store_not_configured":
            return {"ok": False, "error": "管理面没有接身份库"}
        return {"ok": False, "error": "身份库读不了（%s）" % (exc.detail or exc.code)}
    if detail is None:
        return not_found
    return org_views.chat_organization_detail(detail)


def _models_list(raw) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, list):
        return [str(item) for item in parsed]
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def _status_active_counts(main, conn, column: str) -> dict[str, tuple[int, int]]:
    """按归属列（user_id / agent_id）统计密钥总数与启用中数（status == "active"，#250 统一口径）。"""
    status_maps = main._load_key_status_maps(conn)
    if status_maps is None:
        return {}
    optional = status_optional_select(main, conn)
    now_unix = int(datetime.now(timezone.utc).timestamp())
    counts: dict[str, tuple[int, int]] = {}
    for row in conn.execute(
        "SELECT k.id, k.enabled, k.user_id, k.organization_id, k.team_id, k.project_id, k.agent_id, "
        f"k.is_service_account, k.tenant_id AS _tenant_id{optional} FROM virtual_keys k "
        f"WHERE k.{column} IS NOT NULL"
    ).fetchall():
        key_row = dict(row)
        attach_key_status(main, key_row, status_maps, now_unix)
        owner = str(key_row[column])
        total, active_total = counts.get(owner, (0, 0))
        total += 1
        if key_row["status"] == "active":
            active_total += 1
        counts[owner] = (total, active_total)
    return counts


def _identity_model_missing_text(missing: list[str]) -> str:
    return (
        "身份库缺少新身份模型表/列（缺："
        + "、".join(missing)
        + "），请运行迁移 admin migrate --keys <path> 补齐"
    )


def tool_list_users(args: dict) -> dict:
    """内部用户清单（身份模型）：登录名、展示名、类型、启停、组织/团队关系与名下密钥数。"""
    main = _admin()
    path = _keys_store()
    if not path or not Path(path).exists():
        return {
            "ok": False,
            "error": "管理面没有接身份库：请先配置 GATEWAY_KEYS_SQLITE_PATH 指向网关身份库",
        }
    wanted_org = str(args.get("org") or "").strip()
    wanted_team = str(args.get("team") or "").strip()
    wanted_status = str(args.get("status") or "").strip()
    if wanted_status and wanted_status not in ("invited", "active", "disabled"):
        return {"ok": False, "error": "status 只能是 invited / active / disabled"}
    needle = str(args.get("q") or "").strip().lower()
    try:
        conn = _ro(path)
        try:
            missing = missing_identity_model(main, conn)
            if missing:
                return {"ok": False, "error": _identity_model_missing_text(missing)}
            raw_users = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, tenant_id, kind, login_name, display_name, enabled, status FROM users ORDER BY id"
                ).fetchall()
            ]
            memberships: dict[str, list[dict]] = {}
            for row in conn.execute(
                "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY organization_id"
            ).fetchall():
                memberships.setdefault(row["user_id"], []).append(
                    {"organization_id": row["organization_id"], "role": row["user_role"], "enabled": bool(row["enabled"])}
                )
            team_members: dict[str, list[dict]] = {}
            for row in conn.execute(
                "SELECT user_id, team_id, role, enabled FROM team_memberships ORDER BY team_id"
            ).fetchall():
                team_members.setdefault(row["user_id"], []).append(
                    {"team_id": row["team_id"], "role": row["role"], "enabled": bool(row["enabled"])}
                )
            key_counts = _status_active_counts(main, conn, "user_id")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {
            "ok": False,
            "error": "身份库读不了（%s）：请检查身份库文件是否存在、管理面是否有读权限" % type(exc).__name__,
        }
    out = []
    for user in raw_users:
        orgs = memberships.get(user["id"], [])
        teams = team_members.get(user["id"], [])
        if wanted_org and not any(item["organization_id"] == wanted_org for item in orgs):
            continue
        if wanted_team and not any(item["team_id"] == wanted_team for item in teams):
            continue
        if wanted_status and user.get("status") != wanted_status:
            continue
        if needle and needle not in " ".join(str(user.get(key) or "") for key in ("id", "login_name", "display_name")).lower():
            continue
        total, enabled_total = key_counts.get(user["id"], (0, 0))
        out.append(
            {
                "id": user["id"],
                "tenant_id": user.get("tenant_id"),
                "kind": user.get("kind"),
                "login_name": user.get("login_name"),
                "display_name": user.get("display_name"),
                "enabled": bool(user.get("enabled")),
                "status": user.get("status"),
                "org_ids": [item["organization_id"] for item in orgs],
                "team_ids": [item["team_id"] for item in teams],
                "key_count": total,
                "enabled_key_count": enabled_total,
            }
        )
    return {"ok": True, "users": out[:200], "total": len(out)}


def _team_query_error_text(exc: TeamQueryError) -> str:
    if exc.code == "keys_store_not_configured":
        return "管理面没有接身份库"
    if exc.code == "identity_model_not_ready":
        return exc.detail or "身份库还没有新身份模型表/列，先运行 admin migrate --keys <path> 补齐"
    if exc.code == "keys_unreadable":
        cause = type(exc.__cause__).__name__ if exc.__cause__ is not None else "读取失败"
        return "身份库读不了（%s）" % cause
    return exc.detail or exc.code or "团队查询失败"


def _team_scope(ctx: dict | None, action: str) -> tuple[dict | None, dict | None]:
    """团队类对话工具的会话上下文与数据范围：缺上下文、无效范围或无绑定一律失败关闭。"""
    main = _admin()
    if not isinstance(ctx, dict) or not str(ctx.get("account_id") or "").strip():
        return None, {"ok": False, "error": "缺少有效的会话上下文，无法确定%s可见范围" % action}
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    if (
        not isinstance(scope, dict)
        or scope.get("invalid")
        or not (scope.get("unrestricted") or scope.get("org_ids") or scope.get("org_id"))
    ):
        return None, {"ok": False, "error": "当前会话的数据范围无效或未绑定，不能查询%s" % action}
    return scope, None


def tool_list_teams(args: dict, ctx: dict | None = None) -> dict:
    """团队清单（身份模型）：所属组织可读名、启停、模型名单与可见的成员/项目/密钥计数。

    与页面 /api/teams 共用同一只读逻辑与可见范围；要求显式会话上下文，缺上下文、
    无账号、无效范围或无绑定一律失败关闭零数据。
    """
    scope, error = _team_scope(ctx, "团队")
    if error is not None:
        return error
    params = args if isinstance(args, dict) else {}
    try:
        rows = _query_teams_list(
            _admin(),
            scope,
            org=params.get("org"),
            q=params.get("q"),
            member=params.get("member"),
        )
    except TeamQueryError as exc:
        return {"ok": False, "error": _team_query_error_text(exc)}
    return {"ok": True, "teams": rows[:200], "total": len(rows)}


def tool_team_detail(args: dict, ctx: dict | None = None) -> dict:
    """团队详情：与页面 /api/teams/{team_id} 同口径（含成员花费/预算、可见项目与脱敏密钥）。"""
    scope, error = _team_scope(ctx, "团队")
    if error is not None:
        return error
    params = args if isinstance(args, dict) else {}
    team_id = str(params.get("team_id") or "").strip()
    if not team_id:
        return {"ok": False, "error": "未找到该团队，或当前账号无权查看"}
    try:
        detail = _query_team_detail(_admin(), scope, team_id)
    except TeamQueryError as exc:
        return {"ok": False, "error": _team_query_error_text(exc)}
    if detail is None:
        return {"ok": False, "error": "未找到该团队，或当前账号无权查看"}
    return {
        "ok": True,
        "team": detail["team"],
        "members": detail["members"],
        "projects": detail["projects"],
        "keys": [
            {**key, "status_text": STATUS_TEXT.get(key.get("status"), key.get("status"))}
            for key in detail["keys"]
        ],
        "member_count": len(detail["members"]),
        "project_count": len(detail["projects"]),
        "key_count": len(detail["keys"]),
    }


def tool_list_projects(args: dict) -> dict:
    """项目清单（身份模型）：所属团队与组织、启停、模型名单与密钥计数。"""
    main = _admin()
    path = _keys_store()
    if not path or not Path(path).exists():
        return {"ok": False, "error": "管理面没有接身份库"}
    wanted_team = str(args.get("team") or "").strip()
    needle = str(args.get("q") or "").strip().lower()
    try:
        conn = _ro(path)
        try:
            cols = main._optional_columns(conn, "projects", ("models",))
            extra = "p.models, " if "models" in cols else ""
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT p.id, p.tenant_id, p.team_id, p.project_alias, p.name, p.description, p.enabled, "
                    + extra
                    + "t.name AS team_name, t.organization_id AS organization_id"
                    " FROM projects p LEFT JOIN teams t ON t.id = p.team_id ORDER BY p.id"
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
        return {"ok": False, "error": "身份库缺少新身份模型表或读不了（%s）" % type(exc).__name__}
    out = []
    for row in rows:
        if wanted_team and row.get("team_id") != wanted_team:
            continue
        if needle and needle not in " ".join(str(row.get(key) or "") for key in ("id", "name", "project_alias")).lower():
            continue
        item = {
            "id": row["id"],
            "tenant_id": row.get("tenant_id"),
            "team_id": row.get("team_id"),
            "team_name": row.get("team_name"),
            "organization_id": row.get("organization_id"),
            "name": row.get("name"),
            "project_alias": row.get("project_alias"),
            "description": row.get("description"),
            "enabled": bool(row.get("enabled")),
            "key_count": key_counts.get(row["id"], 0),
        }
        if "models" in row:
            item["models"] = _models_list(row.get("models"))
        out.append(item)
    return {"ok": True, "projects": out[:200], "total": len(out)}


def tool_list_agents(args: dict) -> dict:
    """Agent 清单（身份模型）：名称、启停、隔离开关与名下密钥计数。"""
    main = _admin()
    path = _keys_store()
    if not path or not Path(path).exists():
        return {"ok": False, "error": "管理面没有接身份库"}
    needle = str(args.get("q") or "").strip().lower()
    try:
        conn = _ro(path)
        try:
            missing = missing_identity_model(main, conn)
            if missing:
                return {"ok": False, "error": _identity_model_missing_text(missing)}
            rows = [
                dict(row)
                for row in conn.execute("SELECT id, tenant_id, name, enabled, kill_switch FROM agents ORDER BY id").fetchall()
            ]
            key_counts = _status_active_counts(main, conn, "agent_id")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"ok": False, "error": "身份库缺少新身份模型表或读不了（%s）" % type(exc).__name__}
    out = []
    for row in rows:
        if needle and needle not in " ".join(str(row.get(key) or "") for key in ("id", "name")).lower():
            continue
        total, enabled_total = key_counts.get(row["id"], (0, 0))
        out.append(
            {
                "id": row["id"],
                "tenant_id": row.get("tenant_id"),
                "name": row.get("name"),
                "enabled": bool(row.get("enabled")),
                "kill_switch": bool(row.get("kill_switch")),
                "key_count": total,
                "enabled_key_count": enabled_total,
            }
        )
    return {"ok": True, "agents": out[:200], "total": len(out)}


def tool_list_dictionary(args: dict) -> dict:
    """归属字典条目（M1.4）：应用 / 工具两类，含启用状态与默认密钥引用数。"""
    main = _admin()
    path = _keys_store()
    if not path or not Path(path).exists():
        return {"ok": False, "error": "管理面没有接身份库"}
    kind = str(args.get("kind") or "").strip()
    if kind and kind not in ("application", "tool"):
        return {"ok": False, "error": "kind 只能是 application / tool"}
    try:
        conn = _ro(path)
        try:
            cols = main._optional_columns(conn, "dictionary_entries", ("kind", "id", "tenant_id", "name", "enabled"))
            if len(cols) < 5:
                return {
                    "ok": False,
                    "error": "身份库还没有归属字典表（dictionary_entries），先运行 admin migrate --keys <path> 补齐",
                }
            sql = "SELECT kind, id, name, enabled FROM dictionary_entries WHERE kind IN ('application','tool')"
            params: tuple = ()
            if kind:
                sql += " AND kind = ?"
                params = (kind,)
            rows = [dict(row) for row in conn.execute(sql + " ORDER BY kind, id LIMIT 200", params).fetchall()]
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
        return {"ok": False, "error": "身份库读不了（%s）" % type(exc).__name__}
    entries = []
    for row in rows:
        entry = {
            "kind": row.get("kind"),
            "id": row.get("id"),
            "name": row.get("name"),
            "enabled": bool(row.get("enabled")),
            "default_key_count": counts.get((str(row.get("kind") or ""), str(row.get("id") or "")), 0),
        }
        entries.append(entry)
    return {"ok": True, "entries": entries, "total": len(entries)}


def tool_list_prices(args: dict) -> dict:
    """模型价格表（M5.4）：各价格条目的版本、原币单价、生效期与状态；可按 id / model 过滤。"""
    main = _admin()
    wanted_id = str(args.get("id") or "").strip()
    wanted_model = str(args.get("model") or "").strip()
    try:
        rows = pricing_service.list_prices(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            id_filter=wanted_id or None,
            model_filter=wanted_model or None,
            limit=200,
        )
    except pricing_service.PricingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "管理库读不了（%s）" % type(exc).__name__}
    now = time.time()
    for row in rows:
        row["state"] = main._price_state(now, row.get("effective_from"), row.get("effective_to"))
    return {"ok": True, "prices": rows, "total": len(rows)}


def tool_list_model_aliases(args: dict) -> dict:
    """模型别名（M3.4）：别名 → 实际模型 → 计价模型的三段映射、启停与更新时间；可按 alias 精确过滤。"""
    main = _admin()
    wanted_alias = str(args.get("alias") or "").strip()
    try:
        rows = pricing_service.list_model_aliases(
            main.ADMIN_DB, alias_filter=wanted_alias or None, limit=200,
        )
    except pricing_service.PricingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "管理库读不了（%s）" % type(exc).__name__}
    return {"ok": True, "aliases": rows, "total": len(rows)}


def tool_list_endpoint_price_bindings(args: dict) -> dict:
    """接入点价格绑定（M2.7）：接入点编号、绑定的价格条目、登记库补全信息与绑定价摘要；可按 endpoint_id 过滤。"""
    main = _admin()
    wanted_endpoint = str(args.get("endpoint_id") or "").strip()
    try:
        rows = pricing_service.list_endpoint_bindings(
            main.ADMIN_DB, main.REGISTRY_DB,
            endpoint_filter=wanted_endpoint or None, limit=200,
        )
        registry_ok = pricing_service.binding_registry_available(main.REGISTRY_DB)
    except pricing_service.PricingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "管理库读不了（%s）" % type(exc).__name__}
    return {
        "ok": True,
        "bindings": rows,
        "total": len(rows),
        "registry_available": registry_ok,
    }


def tool_list_price_rules(args: dict) -> dict:
    """计价规则集（V1.2 WP1）：各规则条目的版本、模型、服务商、协议面、币种、定价模型类型、基础价格、生效期、状态与规则内容；可按 id / model / provider_id 过滤。"""
    main = _admin()
    wanted_id = str(args.get("id") or "").strip()
    wanted_model = str(args.get("model") or "").strip()
    wanted_provider = str(args.get("provider_id") or "").strip()
    try:
        rows = pricing_service.list_price_rules(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            id_filter=wanted_id or None,
            model_filter=wanted_model or None,
            provider_id_filter=wanted_provider or None,
            limit=200,
        )
    except pricing_service.PricingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "管理库读不了（%s）" % type(exc).__name__}
    return {"ok": True, "rules": rows, "total": len(rows)}


def _draft_summary(draft: dict) -> dict:
    """草案摘要：只给能看懂的字段与核对项，不回传整页模板文本或完整 rule_json。"""
    price = draft.get("base_price") if isinstance(draft.get("base_price"), dict) else None
    rule = draft.get("rule") if isinstance(draft.get("rule"), dict) else None
    price_fields = (price or {}).get("fields") or {}
    rule_fields = (rule or {}).get("fields") or {}
    rule_json = rule_fields.get("rule_json")
    rule_obj = rule_json if isinstance(rule_json, dict) else {}
    components = rule_obj.get("components")
    modifiers = rule_obj.get("modifiers")
    summary = {
        "draft_id": draft.get("draft_id"),
        "source": draft.get("source"),
        "match": draft.get("match"),
        "base_price": None,
        "rule": None,
        "needs_review": bool(draft.get("needs_review")),
        "review_reasons": list(draft.get("review_reasons") or []),
        "unmodeled_terms": list(draft.get("unmodeled_terms") or []),
    }
    if draft.get("evidence"):
        summary["evidence"] = list(draft.get("evidence") or [])[:3]
    if price is not None:
        summary["base_price"] = {
            "mode": price.get("mode"),
            "entry_id": price.get("entry_id"),
            "latest_version": price.get("latest_version"),
            "suggested_effective_from": price.get("suggested_effective_from"),
            "provider_id": price_fields.get("provider_id"),
            "model": price_fields.get("model"),
            "native_format": price_fields.get("native_format"),
            "currency": price_fields.get("currency"),
            "input_price_micros": price_fields.get("input_price_micros"),
            "output_price_micros": price_fields.get("output_price_micros"),
            "cache_read_price_micros": price_fields.get("cache_read_price_micros"),
            "cache_write_price_micros": price_fields.get("cache_write_price_micros"),
            "note": price_fields.get("note"),
        }
    if rule is not None:
        summary["rule"] = {
            "mode": rule.get("mode"),
            "entry_id": rule.get("entry_id"),
            "latest_version": rule.get("latest_version"),
            "suggested_effective_from": rule.get("suggested_effective_from"),
            "provider_id": rule_fields.get("provider_id"),
            "model": rule_fields.get("model"),
            "native_format": rule_fields.get("native_format"),
            "currency": rule_fields.get("currency"),
            "base_price_id": rule_fields.get("base_price_id"),
            "pricing_model_type": rule_fields.get("pricing_model_type"),
            "rule_keys": sorted(str(key) for key in rule_obj.keys()),
            "rule_component_count": len(components) if isinstance(components, list) else 0,
            "rule_modifier_count": len(modifiers) if isinstance(modifiers, list) else 0,
            "note": rule_fields.get("note"),
        }
    return summary


def tool_list_official_price_drafts(args: dict) -> dict:
    """官方计价草案摘要（V1.2 WP5E-1）：按接入方、模型与可选协议面/币种匹配内置模板，给出建议新建或递增的价格与规则版本、费率摘要、来源与待核对项；只读，不写库。"""
    main = _admin()
    try:
        result = pricing_drafts_service.resolve_drafts(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            provider_id=args.get("provider_id"),
            model=args.get("model"),
            preset_id=args.get("preset_id"),
            native_format=args.get("native_format"),
            currency=args.get("currency"),
        )
    except pricing_drafts_service.PricingDraftError as exc:
        return {"ok": False, "error": str(exc.detail)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "草案解析失败（%s）" % type(exc).__name__}
    drafts = [_draft_summary(item) for item in result.get("drafts") or [] if isinstance(item, dict)]
    return {
        "ok": True,
        "template_version": result.get("template_version"),
        "sampled_at": result.get("sampled_at"),
        "drafts": drafts,
        "total": len(drafts),
        "note": "草案只是参考，不写库；确认发布仍走 propose_price_publish / propose_price_rule_publish 表单与二次认证",
    }


def tool_list_provider_fees(args: dict) -> dict:
    """平台费与 BYOK 费（V1.2 WP2）：各费用条目的版本、名称、类型、基数、币种、条件与效果配置、收费去向、生效期与状态；可按 id / provider_id / fee_type 过滤。"""
    main = _admin()
    wanted_id = str(args.get("id") or "").strip()
    wanted_provider = str(args.get("provider_id") or "").strip()
    wanted_type = str(args.get("fee_type") or "").strip()
    try:
        rows = pricing_service.list_provider_fees(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            id_filter=wanted_id or None,
            provider_id_filter=wanted_provider or None,
            fee_type_filter=wanted_type or None,
            limit=200,
        )
    except pricing_service.PricingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "管理库读不了（%s）" % type(exc).__name__}
    return {"ok": True, "fees": rows, "total": len(rows)}


def tool_list_credit_packs(args: dict) -> dict:
    """积分包与充值目录（V1.2 WP3）：各条目版本、名称、类型（pack / balance_topup / extra_usage）、币种、价格 / 面额 / 有效期 / 限制 / 资格 / 应用 / 退款配置、生效期与状态；可按 id / provider_id / kind 过滤。"""
    main = _admin()
    wanted_id = str(args.get("id") or "").strip()
    wanted_provider = str(args.get("provider_id") or "").strip()
    wanted_kind = str(args.get("kind") or "").strip()
    try:
        rows = pricing_service.list_credit_packs(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            id_filter=wanted_id or None,
            provider_id_filter=wanted_provider or None,
            kind_filter=wanted_kind or None,
            limit=200,
        )
    except pricing_service.PricingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "管理库读不了（%s）" % type(exc).__name__}
    return {"ok": True, "packs": rows, "total": len(rows)}


def tool_list_billing_plans(args: dict) -> dict:
    """订阅套餐与持有（V1.2 WP4）：套餐条目的版本、产品线、档位、币种、价格 / 额度池 / 抵扣 / 限速 / 超限 / 资格配置、生效期与状态；传 holdings=true 时同时列出套餐持有实例（可再按 state 过滤）。"""
    main = _admin()
    wanted_id = str(args.get("id") or "").strip()
    wanted_provider = str(args.get("provider_id") or "").strip()
    wanted_line = str(args.get("product_line") or "").strip()
    include_holdings = bool(args.get("holdings"))
    wanted_state = str(args.get("state") or "").strip()
    try:
        rows = pricing_service.list_billing_plans(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            id_filter=wanted_id or None,
            provider_id_filter=wanted_provider or None,
            product_line_filter=wanted_line or None,
            limit=200,
        )
        result: dict = {"ok": True, "plans": rows, "total": len(rows)}
        if include_holdings:
            holdings = pricing_service.list_billing_plan_holdings(
                main.ADMIN_DB,
                main.REGISTRY_DB,
                provider_id_filter=wanted_provider or None,
                plan_id_filter=wanted_id or None,
                state_filter=wanted_state or None,
                limit=200,
            )
            result["holdings"] = holdings
            result["holdings_total"] = len(holdings)
        return result
    except pricing_service.PricingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "管理库读不了（%s）" % type(exc).__name__}



def tool_list_subscription_templates(args: dict) -> dict:
    """订阅方案模板目录（M5.15）：按厂商 → 周期 → 档位列出官方模板（价格周期、额度池、抵扣规则、模型白名单与未建模条款）；可按 preset_id 或 model 过滤。"""
    preset_id = str(args.get("preset_id") or "").strip() or None
    model = str(args.get("model") or "").strip() or None
    try:
        result = subscription_service.list_templates(preset_id=preset_id, model=model)
    except subscription_service.SubscriptionError as exc:
        return {"ok": False, "error": exc.detail}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "订阅模板读不了（%s）" % type(exc).__name__}
    templates = result.get("templates") or []
    return {
        "ok": True,
        "template_version": result.get("template_version"),
        "templates": templates,
        "total": len(templates),
    }


def tool_list_subscriptions(args: dict) -> dict:
    """订阅实例列表（M5.15 / M5.16）：套餐、周期起止、支付金额、生效状态、接入绑定与模型白名单；传 id 查单个订阅。"""
    main = _admin()
    subscription_id = str(args.get("id") or "").strip()
    state = str(args.get("state") or "").strip() or None
    if state is not None and state not in ("active", "scheduled", "expired", "cancelled", "invalid"):
        return {"ok": False, "error": "state 只能是 active / scheduled / expired / cancelled / invalid"}
    try:
        if subscription_id:
            row = subscription_service.get_subscription(main.ADMIN_DB, main.REGISTRY_DB, subscription_id)
            if row is None:
                return {"ok": False, "error": "找不到订阅：" + subscription_id}
            return {"ok": True, "subscription": row}
        rows = subscription_service.list_subscriptions(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            preset_id=str(args.get("preset_id") or "").strip() or None,
            provider_id=str(args.get("provider_id") or "").strip() or None,
            product_line=str(args.get("product_line") or "").strip() or None,
            model=str(args.get("model") or "").strip() or None,
            state=state,
        )
    except subscription_service.SubscriptionError as exc:
        return {"ok": False, "error": exc.detail}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "订阅读不了（%s）" % type(exc).__name__}
    return {"ok": True, "subscriptions": rows, "total": len(rows)}


def tool_list_subscription_costs(args: dict) -> dict:
    """订阅成本分摊（M5.17 / M5.18）：账期列表、订阅账单、用量评级与分摊明细、参考单价、未分摊 / 未评级汇总；可按 period、view、group_by 过滤。"""
    from server.subscriptions import cost as subscription_cost_service

    main = _admin()
    period = str(args.get("period") or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m")
    if not subscription_cost_service.valid_period(period):
        return {"ok": False, "error": "period 必须是 YYYY-MM"}
    view = str(args.get("view") or "").strip() or "overview"
    if view not in ("overview", "periods", "bills", "allocation"):
        return {"ok": False, "error": "view 只能是 overview / periods / bills / allocation"}
    group_by = str(args.get("group_by") or "").strip() or None
    if group_by is not None and group_by not in ("org", "project", "model", "key"):
        return {"ok": False, "error": "group_by 只能是 org / project / model / key"}
    try:
        if view == "periods":
            return {"ok": True, "periods": subscription_service.list_periods(main.ADMIN_DB, main.REGISTRY_DB)}
        if view == "bills":
            result = subscription_service.list_bills(main.ADMIN_DB, main.REGISTRY_DB, period)
            return {"ok": True, **result}
        if view == "allocation":
            allocation = subscription_service.read_allocation(
                main.ADMIN_DB, main.USAGE_DB, main.REGISTRY_DB, period, group_by
            )
            allocation.pop("all_lines", None)
            return {"ok": True, **allocation}
        periods = subscription_service.list_periods(main.ADMIN_DB, main.REGISTRY_DB)
        bills = subscription_service.list_bills(main.ADMIN_DB, main.REGISTRY_DB, period)
        effective_group = group_by or "org"
        allocation = subscription_service.read_allocation(
            main.ADMIN_DB, main.USAGE_DB, main.REGISTRY_DB, period, effective_group
        )
        allocation.pop("all_lines", None)
    except subscription_service.SubscriptionError as exc:
        return {"ok": False, "error": exc.detail}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "订阅成本数据读不了（%s）" % type(exc).__name__}
    return {
        "ok": True,
        "period": period,
        "group_by": effective_group,
        "periods": periods,
        "bills": bills,
        "allocation": allocation,
    }



def tool_tracking_status(args: dict) -> dict:
    """上游动态跟踪状态只读摘要（M15.12）：待处理提案统计与最新几条、最近一次运行、启用来源与最近失败来源。
    边界：只给摘要，不返回原文快照、整页内容或提案原始拟改字段；不会触发抓取或写入。
    """
    from server.tracking import api as tracking_api
    from server.tracking import common as tracking_common

    main = _admin()
    raw = args.get("latest", 5)
    if isinstance(raw, bool):
        return {"ok": False, "error": "latest 必须是 1 到 20 的整数"}
    try:
        latest = int(raw if raw is not None and raw != "" else 5)
    except (TypeError, ValueError):
        return {"ok": False, "error": "latest 必须是 1 到 20 的整数"}
    if latest < 1 or latest > 20:
        return {"ok": False, "error": "latest 必须是 1 到 20 的整数"}
    try:
        overview = tracking_api.overview_data(main.ADMIN_DB, main.REGISTRY_DB, latest_limit=latest)
        providers_payload = tracking_api.providers_data(main.ADMIN_DB, main.REGISTRY_DB)
        runs_payload = tracking_api.runs_data(main.ADMIN_DB, limit=5)
    except tracking_api.store.TrackingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "跟踪状态读不了（%s）" % type(exc).__name__}

    proposals = []
    for item in overview.get("latest_proposals") or []:
        if not isinstance(item, dict):
            continue
        proposals.append(
            {
                "id": item.get("id"),
                "provider_id": item.get("provider_id"),
                "change_type": item.get("change_type"),
                "change_level": item.get("change_level"),
                "title": item.get("title"),
                "target_op": item.get("target_op"),
                "effective_from": item.get("effective_from"),
                "source_id": item.get("source_id"),
                "source_url": tracking_common.redact_text(item.get("source_url"), 500) or None,
                "confidence": item.get("confidence"),
                "merge_count": item.get("merge_count"),
                "updated_at": item.get("updated_at"),
            }
        )
    last_run = overview.get("last_run")
    if isinstance(last_run, dict):
        last_run = {
            key: last_run.get(key)
            for key in (
                "run_id", "started_at", "finished_at", "trigger", "status", "provider_count",
                "source_count", "changed_count", "failed_count", "analysis_mode", "triggered_by",
            )
        } | {"error_summary": tracking_common.redact_text(last_run.get("error_summary"), 300) or None}

    enabled_sources: list[dict] = []
    failed_sources: list[dict] = []
    for provider in providers_payload.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        provider_id = str(provider.get("provider_id") or "")
        for source in provider.get("sources") or []:
            if not isinstance(source, dict):
                continue
            entry = {
                "provider_id": provider_id,
                "source_id": source.get("source_id"),
                "kind": source.get("kind"),
                "label": source.get("label") or "",
                "url": tracking_common.redact_text(source.get("url"), 500) or None,
                "last_checked_at": source.get("last_checked_at"),
                "last_changed_at": source.get("last_changed_at"),
                "last_http_status": source.get("last_http_status"),
            }
            if source.get("enabled"):
                enabled_sources.append(entry)
            if str(source.get("last_error") or "").strip():
                failed_sources.append(
                    entry
                    | {
                        "last_error": tracking_common.redact_text(source.get("last_error"), 200),
                        "last_checked_at": source.get("last_checked_at"),
                    }
                )
    failed_sources.sort(key=lambda item: str(item.get("last_checked_at") or ""), reverse=True)

    recent_failures: list[dict] = []
    for run in runs_payload.get("runs") or []:
        if not isinstance(run, dict):
            continue
        for item in run.get("items") or []:
            if not isinstance(item, dict) or item.get("status") != "failed":
                continue
            recent_failures.append(
                {
                    "run_id": run.get("run_id"),
                    "started_at": run.get("started_at"),
                    "provider_id": item.get("provider_id"),
                    "source_id": item.get("source_id"),
                    "http_status": item.get("http_status"),
                    "error": tracking_common.redact_text(item.get("error"), 200) or None,
                }
            )
    return {
        "ok": True,
        "sampled_at": overview.get("sampled_at"),
        "pending": overview.get("pending") or {"total": 0, "by_type": {}},
        "latest_proposals": proposals,
        "last_run": last_run,
        "enabled_sources": enabled_sources,
        "failed_sources": failed_sources[:10],
        "recent_failures": recent_failures[:10],
        "note": "只读摘要：不返回原文快照、整页内容与提案原始拟改字段；触发抓取请用 tracking_run 表单。",
    }


def tool_list_tracking_sources(args: dict) -> dict:
    """上游动态跟踪来源清单：按接入方列出模板来源 / 覆盖来源、启停与最近检查结果；只读，不触发抓取。"""
    from server.tracking import api as tracking_api
    from server.tracking import common as tracking_common

    main = _admin()
    provider_id = str(args.get("provider_id") or "").strip() or None
    if provider_id is not None and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        return {"ok": False, "error": "provider_id 只能是 1 到 64 位小写字母、数字、- 和 _" }
    try:
        payload = tracking_api.providers_data(main.ADMIN_DB, main.REGISTRY_DB)
    except tracking_api.store.TrackingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "跟踪来源读不了（%s）" % type(exc).__name__}
    rows: list[dict] = []
    for provider in payload.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        pid = str(provider.get("provider_id") or "")
        if provider_id is not None and pid != provider_id:
            continue
        for source in provider.get("sources") or []:
            if not isinstance(source, dict):
                continue
            rows.append(
                {
                    "provider_id": pid,
                    "provider_name": provider.get("name"),
                    "provider_enabled": bool(provider.get("enabled")),
                    "tracking_enabled": bool(provider.get("tracking_enabled")),
                    "scope_status": provider.get("scope_status"),
                    "source_id": source.get("source_id"),
                    "kind": source.get("kind"),
                    "label": source.get("label") or "",
                    "url": tracking_common.redact_text(source.get("url"), 500) or None,
                    "enabled": bool(source.get("enabled")),
                    "origin": source.get("origin") or "template",
                    "template_overridden": bool(source.get("template_overridden")),
                    "last_checked_at": source.get("last_checked_at"),
                    "last_changed_at": source.get("last_changed_at"),
                    "last_http_status": source.get("last_http_status"),
                    "last_error": tracking_common.redact_text(source.get("last_error"), 200) or None,
                }
            )
    return {
        "ok": True,
        "sampled_at": payload.get("sampled_at"),
        "sources": rows,
        "returned": len(rows),
        "note": "只读：只给来源配置与最近检查摘要，不返回原文快照、页面正文或抓取内容。",
    }


def tool_list_tracking_runs(args: dict) -> dict:
    """上游动态跟踪运行记录：最近若干次运行的触发、状态、计数与失败明细摘要；只读。"""
    from server.tracking import api as tracking_api
    from server.tracking import common as tracking_common

    main = _admin()
    raw = args.get("limit", 10)
    if isinstance(raw, bool):
        return {"ok": False, "error": "limit 必须是 1 到 20 的整数"}
    try:
        limit = int(raw if raw not in (None, "") else 10)
    except (TypeError, ValueError):
        return {"ok": False, "error": "limit 必须是 1 到 20 的整数"}
    if limit < 1 or limit > 20:
        return {"ok": False, "error": "limit 必须是 1 到 20 的整数"}
    try:
        payload = tracking_api.runs_data(main.ADMIN_DB, limit=limit)
    except tracking_api.store.TrackingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "跟踪运行读不了（%s）" % type(exc).__name__}
    runs: list[dict] = []
    for run in payload.get("runs") or []:
        if not isinstance(run, dict):
            continue
        items = []
        for item in run.get("items") or []:
            if not isinstance(item, dict):
                continue
            items.append(
                {
                    "provider_id": item.get("provider_id"),
                    "source_id": item.get("source_id"),
                    "status": item.get("status"),
                    "http_status": item.get("http_status"),
                    "error": tracking_common.redact_text(item.get("error"), 200) or None,
                }
            )
        runs.append(
            {
                "run_id": run.get("run_id"),
                "started_at": run.get("started_at"),
                "finished_at": run.get("finished_at"),
                "trigger": run.get("trigger"),
                "triggered_by": run.get("triggered_by"),
                "status": run.get("status"),
                "provider_count": run.get("provider_count"),
                "source_count": run.get("source_count"),
                "changed_count": run.get("changed_count"),
                "failed_count": run.get("failed_count"),
                "analysis_mode": run.get("analysis_mode"),
                "error_summary": tracking_common.redact_text(run.get("error_summary"), 300) or None,
                "items": items[:20],
            }
        )
    return {
        "ok": True,
        "sampled_at": payload.get("sampled_at"),
        "runs": runs,
        "returned": len(runs),
        "note": "只读：只给运行摘要与失败项，不返回原文快照或页面正文。",
    }


def tool_list_provider_balances(args: dict) -> dict:
    """上游余额 / 套餐额度最新快照：查询时对缺失或超过 5 分钟的支持类接入方按页面同一规则刷新一次并重读。"""
    from server.system import balance_history, provider_balance

    main = _admin()
    raw = args.get("provider_ids")
    if raw in (None, ""):
        provider_ids = None
    elif isinstance(raw, str):
        provider_ids = raw
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        provider_ids = raw
    else:
        return {"ok": False, "error": "provider_ids 必须是接入方编号数组或逗号分隔文本"}
    try:
        status, payload, refresh = provider_balance.latest_balances_with_auto_refresh(
            provider_ids,
            registry_db=main.REGISTRY_DB,
            admin_db=main.ADMIN_DB,
            gateway_base_url=main.GATEWAY_BASE_URL,
            admin_token=main.GATEWAY_ADMIN_TOKEN,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "上游余额读不了（%s）" % type(exc).__name__}
    if status != 200:
        code = str((payload or {}).get("error") or "provider_balance_unavailable")
        return {"ok": False, "error": provider_balance.ERROR_TEXT.get(code, code)}
    balance_fields = balance_history.BALANCE_ITEM_FIELDS
    pool_fields = balance_history.QUOTA_POOL_FIELDS
    rows = []
    for item in (payload or {}).get("providers") or []:
        if not isinstance(item, dict):
            continue
        latest = item.get("latest") if isinstance(item.get("latest"), dict) else {}
        raw_balance = latest.get("balance") if isinstance(latest.get("balance"), dict) else {}
        raw_quota = latest.get("quota") if isinstance(latest.get("quota"), dict) else {}
        balances = [
            {key: entry.get(key) for key in balance_fields if key in entry}
            for entry in (raw_balance.get("items") or [])[:5]
            if isinstance(entry, dict)
        ]
        quota_pools = [
            {key: entry.get(key) for key in pool_fields if key in entry}
            for entry in (raw_quota.get("pools") or [])[:5]
            if isinstance(entry, dict)
        ]
        support = item.get("support")
        reason = item.get("unsupported_reason")
        if isinstance(reason, str) and reason:
            unsupported_reason_text = provider_balance.unsupported_reason_text(reason)
        elif support == "unknown":
            unsupported_reason_text = provider_balance.unsupported_reason_text("presets_unavailable")
        else:
            unsupported_reason_text = None
        error_code = latest.get("error_code")
        error_text = (
            provider_balance.error_text(error_code)
            if isinstance(error_code, str) and error_code
            else None
        )
        summary = provider_balance.provider_balance_summary(item)
        rows.append(
            {
                "provider_id": item.get("provider_id"),
                "provider_name": item.get("provider_name"),
                "enabled": bool(item.get("enabled")),
                "support": support,
                "support_label": provider_balance.support_label(support),
                "unsupported_reason": reason,
                "unsupported_reason_text": unsupported_reason_text,
                "latest_status": latest.get("status"),
                "fetched_at": latest.get("fetched_at"),
                "error_code": error_code,
                "error_text": error_text,
                "last_success_at": item.get("last_success_at"),
                "balances": balances,
                "quota_pools": quota_pools,
                "quota_windows": provider_balance.derive_quota_windows(quota_pools),
                "summary_kind": summary["summary_kind"],
                "status_text": summary["status_text"],
                "summary_text": summary["summary_text"],
                "summary_value_text": summary["summary_value_text"],
                "attentions": summary["attentions"],
            }
        )
    entries = (payload or {}).get("providers") or []
    return {
        "ok": True,
        "sampled_at": (payload or {}).get("sampled_at"),
        "providers": rows,
        "returned": len(rows),
        "overview": provider_balance.overview_balance_summary(entries),
        "refresh": refresh,
        "note": "查询最新快照并汇总概览计数、单接入方摘要与关注项；查询时对查询范围内缺失或超过 5 分钟的支持类接入方自动刷新一次并重读，新鲜或不支持模板的接入方不发上游请求。以上为上游接入方余额与套餐额度，不是网关本地配额、平台积分账本或估算花费。",
    }


def tool_query_provider_balance(args: dict) -> dict:
    """查询单个接入方的上游余额 / 套餐额度：复用页面单查服务与快照链路，可按 refresh 强制刷新。"""
    from server.system import provider_balance

    provider_id = args.get("provider_id")
    if not isinstance(provider_id, str):
        return {"ok": False, "error": "provider_id 必须是接入方编号字符串"}
    if "refresh" in args and not isinstance(args.get("refresh"), bool):
        return {"ok": False, "error": "refresh 必须是布尔值"}
    refresh = bool(args.get("refresh", False))
    main = _admin()
    try:
        status, payload = provider_balance.query_provider_balance(
            provider_id,
            refresh=refresh,
            registry_db=main.REGISTRY_DB,
            admin_db=main.ADMIN_DB,
            gateway_base_url=main.GATEWAY_BASE_URL,
            admin_token=main.GATEWAY_ADMIN_TOKEN,
        )
    except Exception:  # noqa: BLE001
        return {
            "ok": False,
            "error": provider_balance.ERROR_TEXT.get("balance_error", "上游余额查询失败"),
            "code": "balance_error",
            "upstream_status": None,
            "history_recorded": False,
        }
    payload = payload if isinstance(payload, dict) else {}
    if status == 200 and payload.get("status") == "ok":
        experimental = bool(payload.get("experimental"))
        support = "experimental" if experimental else "supported"
        quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else {"pools": []}
        return {
            "ok": True,
            "provider_id": payload.get("provider_id"),
            "provider_name": payload.get("provider_name"),
            "enabled": bool(payload.get("enabled")),
            "preset_id": payload.get("preset_id"),
            "status": "ok",
            "support": support,
            "support_label": provider_balance.support_label(support),
            "experimental": experimental,
            "fetched_at": payload.get("fetched_at"),
            "cached": bool(payload.get("cached")),
            "balance": payload.get("balance") if isinstance(payload.get("balance"), dict) else {"items": []},
            "quota": quota,
            "quota_windows": provider_balance.derive_quota_windows(quota.get("pools")),
            "history_recorded": bool(payload.get("history_recorded")),
        }
    if status == 200 and payload.get("status") == "unsupported":
        raw_reason = payload.get("reason")
        reason = raw_reason if isinstance(raw_reason, str) and raw_reason else "unsupported"
        support = "unknown" if reason == "presets_unavailable" else "unsupported"
        reason_text = provider_balance.unsupported_reason_text(reason)
        return {
            "ok": True,
            "provider_id": payload.get("provider_id"),
            "provider_name": payload.get("provider_name"),
            "enabled": bool(payload.get("enabled")),
            "preset_id": payload.get("preset_id"),
            "status": "unsupported",
            "support": support,
            "support_label": provider_balance.support_label(support),
            "unsupported_reason": reason,
            "reason_text": reason_text,
            "unsupported_reason_text": reason_text,
            "experimental": bool(payload.get("experimental")),
            "fetched_at": payload.get("fetched_at"),
            "cached": bool(payload.get("cached")),
            "balance": {"items": []},
            "quota": {"pools": []},
            "quota_windows": [],
            "history_recorded": False,
        }
    raw_code = payload.get("error")
    code = raw_code if isinstance(raw_code, str) and raw_code else "balance_error"
    upstream_status = None
    for key in ("upstream_status", "status"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            upstream_status = value
            break
    readable = provider_balance.error_text(code, upstream_status)
    return {
        "ok": False,
        "error": readable,
        "code": code,
        "upstream_status": upstream_status,
        "error_text": readable,
        "history_recorded": bool(payload.get("history_recorded")),
    }


def tool_query_provider_balances(args: dict) -> dict:
    """批量查询接入方上游余额 / 套餐额度：直调页面同一批量查询服务，可按 refresh 强制刷新。"""
    from server.system import provider_balance

    if "refresh" in args and not isinstance(args.get("refresh"), bool):
        return {"ok": False, "error": "refresh 必须是布尔值"}
    refresh = bool(args.get("refresh", False))
    raw = args.get("provider_ids")
    if raw is None or raw == "":
        provider_ids = None
    elif isinstance(raw, str):
        tokens = [part.strip() for part in raw.split(",")]
        if not tokens or len(tokens) > provider_balance.BATCH_MAX_ITEMS:
            return {"ok": False, "error": provider_balance.ERROR_TEXT["invalid_provider_ids"]}
        provider_ids = []
        for token in tokens:
            if token not in provider_ids:
                provider_ids.append(token)
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        if not raw or len(raw) > provider_balance.BATCH_MAX_ITEMS:
            return {"ok": False, "error": provider_balance.ERROR_TEXT["invalid_provider_ids"]}
        provider_ids = []
        for token in raw:
            if token not in provider_ids:
                provider_ids.append(token)
    else:
        return {"ok": False, "error": "provider_ids 必须是接入方编号数组或逗号分隔文本"}
    main = _admin()
    try:
        status, payload = provider_balance.query_balances(
            provider_ids,
            refresh=refresh,
            registry_db=main.REGISTRY_DB,
            admin_db=main.ADMIN_DB,
            gateway_base_url=main.GATEWAY_BASE_URL,
            admin_token=main.GATEWAY_ADMIN_TOKEN,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "上游余额查询失败（%s）" % type(exc).__name__}
    payload = payload if isinstance(payload, dict) else {}
    if status != 200:
        code = str(payload.get("error") or "balance_error")
        return {"ok": False, "error": provider_balance.ERROR_TEXT.get(code, code)}
    results: list[dict] = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        item_status = row.get("status")
        if item_status == "unsupported":
            row["reason_text"] = provider_balance.unsupported_reason_text(row.get("reason"))
        elif item_status == "error":
            upstream_status = row.get("upstream_status")
            if upstream_status is None:
                upstream_status = row.get("gateway_status")
            row["error_text"] = provider_balance.error_text(row.get("error"), upstream_status)
        results.append(row)
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        summary = {"total": len(results), "ok": 0, "unsupported": 0, "error": 0}
        for row in results:
            if row.get("status") == "ok":
                summary["ok"] += 1
            elif row.get("status") == "unsupported":
                summary["unsupported"] += 1
            else:
                summary["error"] += 1
    return {
        "ok": True,
        "queried_at": payload.get("queried_at"),
        "refresh": refresh,
        "summary": summary,
        "results": results,
    }


def tool_list_provider_balance_history(args: dict) -> dict:
    """余额历史与趋势（7/30/90 天）：复用页面历史接口的查询与投影；只读，不调上游、不写快照。"""
    from server.system import provider_balance

    main = _admin()
    try:
        status, payload = provider_balance.history(
            args.get("provider_id"),
            args.get("range"),
            args.get("limit"),
            registry_db=main.REGISTRY_DB,
            admin_db=main.ADMIN_DB,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "余额历史读不了（%s）" % type(exc).__name__}
    if status != 200:
        code = str((payload or {}).get("error") or "balance_history_not_ready")
        return {"ok": False, "error": provider_balance.ERROR_TEXT.get(code, code)}
    data = payload or {}
    return {
        "ok": True,
        "provider_id": data.get("provider_id"),
        "range": data.get("range"),
        "from": data.get("from"),
        "to": data.get("to"),
        "sampled_at": data.get("sampled_at"),
        "retention": data.get("retention"),
        "trend": data.get("trend", {"balance_series": [], "quota_series": []}),
        "snapshots": data.get("snapshots", []),
        "truncated": bool(data.get("truncated", False)),
    }


def tool_list_change_proposals(args: dict) -> dict:
    """上游动态跟踪提案摘要（V1.2 WP5B）：可按状态、变化类型与接入方过滤；返回摘要、状态、生效期、合并次数与证据链接，不返回整页原文与快照。"""
    from server.tracking import store as tracking_store

    main = _admin()
    status = str(args.get("status") or "").strip() or None
    statuses = ("pending", "applying", "applied", "rejected", "ignored", "stale")
    if status is not None and status not in statuses:
        return {"ok": False, "error": "未知的提案状态：" + status}
    change_type = str(args.get("change_type") or "").strip() or None
    types = ("price", "rule", "billing_plan", "credit_pack", "provider_fee", "model", "other")
    if change_type is not None and change_type not in types:
        return {"ok": False, "error": "未知的变化类型：" + change_type}
    provider_id = str(args.get("provider_id") or "").strip() or None
    try:
        limit = max(1, min(int(args.get("limit") or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    try:
        rows = tracking_store.list_proposals(
            main.ADMIN_DB,
            status=status,
            provider_id=provider_id,
            change_type=change_type,
            limit=limit,
        )
    except tracking_store.TrackingNotReady as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "跟踪数据读不了（%s）" % type(exc).__name__}
    proposals = []
    for row in rows:
        payload = row.get("payload_json") if isinstance(row.get("payload_json"), dict) else {}
        urls: list[str] = []
        try:
            detail = tracking_store.get_proposal(main.ADMIN_DB, str(row.get("id")))
        except Exception:  # noqa: BLE001
            detail = None
        if detail:
            for ev in detail.get("evidence") or []:
                url = str(ev.get("url") or "").strip()
                if url and url not in urls:
                    urls.append(url)
                if len(urls) >= 5:
                    break
        proposals.append(
            {
                "id": row.get("id"),
                "provider_id": row.get("provider_id"),
                "change_type": row.get("change_type"),
                "change_level": row.get("change_level"),
                "title": row.get("title"),
                "status": row.get("status"),
                "target_op": row.get("target_op"),
                "summary": str(payload.get("summary") or "")[:300],
                "requires_review": bool(payload.get("requires_review")),
                "effective_from": row.get("effective_from"),
                "effective_to": row.get("effective_to"),
                "confidence": row.get("confidence"),
                "merge_count": row.get("merge_count"),
                "first_seen_at": row.get("first_seen_at"),
                "last_seen_at": row.get("last_seen_at"),
                "updated_at": row.get("updated_at"),
                "applied_change_id": row.get("applied_change_id"),
                "decision_reason": row.get("decision_reason"),
                "evidence_urls": urls,
            }
        )
    return {"ok": True, "proposals": proposals, "total": len(proposals)}

def _registry_rows(table: str, wanted: tuple[str, ...], sql: str, params: tuple = ()) -> tuple[list[dict], str | None]:
    """读登记库；可选列按启动时探测结果拼进 SELECT（%COLS% 占位）。"""
    main = _admin()
    path = main.REGISTRY_DB
    if not path or not Path(path).exists():
        return [], "管理面没有接登记库"
    try:
        conn = _ro(path)
        try:
            cols = main._optional_columns(conn, table, wanted)
            select = (", " + ", ".join(cols)) if cols else ""
            rows = [dict(row) for row in conn.execute(sql.replace("%COLS%", select), params).fetchall()]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [], "登记库读不了（%s）" % type(exc).__name__
    return rows, None


def tool_list_providers(args: dict) -> dict:
    """接入方清单：名称、凭证变量名、启停；不含凭证值（M2.1）。"""
    rows, err = _registry_rows(
        "providers",
        ("logo", "logo_color"),
        "SELECT p.id, p.name, p.credential_ref, p.enabled%COLS% FROM providers p ORDER BY p.id LIMIT 100",
    )
    if err:
        return {"ok": False, "error": err}
    for row in rows:
        row["enabled"] = bool(row.get("enabled"))
    return {"ok": True, "providers": rows, "total": len(rows)}


def tool_list_endpoints(args: dict) -> dict:
    """接入点清单：协议面、上游模型、优先级、启停、上下文与输出上限、模态、思考档（M2.2 / M2.3 / M7.1）。"""
    main = _admin()
    wanted_model = str(args.get("model_name") or "").strip()
    wanted_provider = str(args.get("provider_id") or "").strip()
    rows, err = _registry_rows(
        "endpoints",
        ("model_version", "context_window", "max_output_tokens", "input_modalities", "effort_levels", "effort_default"),
        "SELECT e.id, e.provider_id, e.model_name, e.native_format, e.upstream_model, e.base_url,"
        " e.model_kind, e.priority, e.enabled%COLS% FROM endpoints e"
        " ORDER BY e.model_name, e.priority DESC, e.id LIMIT 200",
    )
    if err:
        return {"ok": False, "error": err}
    items = []
    for row in rows:
        if wanted_model and row.get("model_name") != wanted_model:
            continue
        if wanted_provider and row.get("provider_id") != wanted_provider:
            continue
        row["enabled"] = bool(row.get("enabled"))
        main._decode_json_lists(row)
        items.append(row)
    return {"ok": True, "endpoints": items, "total": len(items)}


def tool_list_keys(args: dict, ctx: dict | None = None) -> dict:
    """虚拟密钥清单：脱敏前缀、归属类型与对象、状态、近况、创建时间、别名、备注、到期；不含哈希与明文（M4.2）。

    与页面 /api/keys 共用同一份只读查询与可见范围口径。调用方必须显式传会话上下文 ctx；
    缺上下文、无账号、无效范围或无绑定关系一律失败关闭零数据，不设缺省全量。
    """
    main = _admin()
    if not isinstance(ctx, dict) or not str(ctx.get("account_id") or "").strip():
        return {"ok": False, "error": "缺少有效的会话上下文，无法确定密钥可见范围"}
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    if (
        not isinstance(scope, dict)
        or scope.get("invalid")
        or not (scope.get("unrestricted") or scope.get("org_ids") or scope.get("org_id"))
    ):
        return {"ok": False, "error": "当前会话的数据范围无效或未绑定，不能查询密钥"}
    params = args if isinstance(args, dict) else {}
    try:
        result = query_keys(main, scope, params)
    except KeyListError as exc:
        if exc.code == "keys_store_not_configured":
            return {"ok": False, "error": "管理面没有接身份库"}
        if exc.code == "identity_model_not_ready":
            return {"ok": False, "error": exc.detail}
        if exc.code == "keys_unreadable":
            return {"ok": False, "error": "身份库读不了（%s）" % type(exc.__cause__).__name__}
        return {"ok": False, "error": exc.detail}
    usage = result.get("usage") or {}
    usage_available = bool(usage.get("available"))
    keys: list[dict] = []
    for row in result.get("keys", []):
        status = row.get("status")
        item = {
            "id": row.get("id"),
            "key_prefix": row.get("key_prefix"),
            "subject_id": row.get("subject_id"),
            "org_id": row.get("org_id"),
            "user_id": row.get("user_id"),
            "team_id": row.get("team_id"),
            "project_id": row.get("project_id"),
            "agent_id": row.get("agent_id"),
            "is_service_account": bool(row.get("is_service_account", False)),
            "default_project_id": row.get("default_project_id"),
            "default_application_id": row.get("default_application_id"),
            "default_tool_id": row.get("default_tool_id"),
            "key_type": key_type_of(row),
            "organization_id": row.get("organization_id"),
            "status": status,
            "status_text": STATUS_TEXT.get(status, status),
        }
        # 老库缺到期列时不返回到期键，与页面列表「缺列不显示到期行」口径一致
        if "expires_at" in row:
            item["expires_at"] = row.get("expires_at")
        # #247 C-1：向后兼容追加创建时间、别名、备注；与 expires_at 同口径，库有列才带、缺列不带
        for field in ("created_at", "key_alias", "note"):
            if field in row:
                item[field] = row.get(field)
        if usage_available:
            for field in ("last_used_at", "month_calls", "month_tokens_in", "month_tokens_out"):
                item[field] = row.get(field)
        keys.append(item)
    return {
        "ok": True,
        "keys": keys[:50],
        "total": len(keys),
        "usage": usage,
    }


def tool_usage_summary(args: dict) -> dict:
    """按统计时区自然日汇总调用数与令牌，按十个维度之一分组（M5.2 日汇总）。"""
    from server.usage import summary as usage_summary_q

    main = _admin()
    path = main.USAGE_DB or ""
    kwargs: dict = {}
    try:
        if args.get("window_days") not in (None, ""):
            kwargs["window_days"] = args.get("window_days")
        else:
            hours = max(1, min(int(args.get("window_hours") or 24), 720))
            kwargs["window_hours"] = hours
        group_by = str(args.get("group_by") or "org")
        out = usage_summary_q.aggregate(
            path,
            group_by=group_by,
            limit=24,
            offset_minutes=main._usage_offset_minutes(),
            **kwargs,
        )
    except (TypeError, ValueError):
        return {"ok": False, "error": "window_hours 必须是整数"}
    except usage_summary_q.UsageSummaryError as exc:
        messages = {
            "usage_db_not_configured": "管理面没有接用量库",
            "usage_summary_not_ready": "用量汇总表未建，请先运行 admin migrate --usage",
            "usage_summary_rebuild_required": "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建",
            "usage_db_unreadable": "用量库读不了",
        }
        return {"ok": False, "error": messages.get(exc.code, exc.detail or exc.code)}
    buckets = [
        {
            "label": row["label"],
            "calls": row["calls"],
            "tokens_in": row["tokens_in"],
            "tokens_out": row["tokens_out"],
        }
        for row in out["rows"]
    ]
    return {
        "ok": True,
        "window_days": out["window_days"],
        "from_day": out["from_day"],
        "to_day": out["to_day"],
        "group_by": group_by,
        "timezone_offset_minutes": out["timezone_offset_minutes"],
        "timezone_label": out["timezone_label"],
        "buckets": buckets,
    }


def tool_usage_unpriced(args: dict) -> dict:
    """未计价跟踪（M5.9）：缺价格 / 缺令牌数 / 无接入点的调用与占比，可按维度与原因下钻。"""
    from server.system import catalog_governance
    from server.usage import summary as usage_summary_q

    main = _admin()
    kwargs: dict = {}
    try:
        if args.get("window_days") not in (None, ""):
            kwargs["window_days"] = args.get("window_days")
        elif args.get("window_hours") not in (None, ""):
            kwargs["window_hours"] = args.get("window_hours")
        out = catalog_governance.unpriced_breakdown(
            main.USAGE_DB or "",
            main.ADMIN_DB,
            group_by=str(args.get("group_by") or "model"),
            reason=args.get("reason"),
            limit=args.get("limit") or 20,
            offset_minutes=main._usage_offset_minutes(),
            registry_db=main.REGISTRY_DB,
            **kwargs,
        )
    except usage_summary_q.UsageSummaryError as exc:
        messages = {
            "usage_db_not_configured": "管理面没有接用量库",
            "usage_summary_not_ready": "用量汇总表未建，请先运行 admin migrate --usage",
            "usage_summary_rebuild_required": "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建",
            "usage_db_unreadable": "用量库读不了",
            "invalid_parameters": "查询参数不合法",
        }
        return {"ok": False, "error": messages.get(exc.code, exc.detail or exc.code)}
    except (TypeError, ValueError):
        return {"ok": False, "error": "查询参数不合法"}
    return {"ok": True, **out}


def _strict_int_arg(value, default):
    if value is None:
        return default, None
    if isinstance(value, bool):
        return None, "必须是整数"
    if isinstance(value, int):
        return value, None
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text), None
    return None, "必须是整数"


def tool_usage_events(args: dict, ctx: dict | None = None) -> dict:
    """按时间、请求编号、组织、密钥、模型、状态检索用量事件（M5.1 / M9.2）；不返回请求内容。

    与页面 /api/usage/events 共用查询：固定列、排序、汇总与分页口径一致；
    老库缺新增可空列时按 null 输出；库不可读失败关闭。
    """
    main = _admin()
    from server.usage import routes as usage_routes

    params = args if isinstance(args, dict) else {}
    path = main.USAGE_DB or ""
    if not path or not Path(path).exists():
        return {"ok": False, "error": "管理面没有接用量库"}

    raw_hours = params.get("hours")
    if raw_hours is None:
        raw_hours = params.get("window_hours")
    hours = 24.0
    if raw_hours is not None:
        if isinstance(raw_hours, bool):
            return {"ok": False, "error": "hours 必须是大于 0 且不超过 8784 的数字"}
        try:
            hours = float(raw_hours)
        except (TypeError, ValueError):
            return {"ok": False, "error": "hours 必须是大于 0 且不超过 8784 的数字"}
        if not math.isfinite(hours) or hours <= 0 or hours > 24 * 366:
            return {"ok": False, "error": "hours 必须是大于 0 且不超过 8784 的数字"}

    limit, problem = _strict_int_arg(params.get("limit"), 50)
    if problem is not None or limit is None or not (1 <= limit <= 500):
        return {"ok": False, "error": "limit 必须是 1–500 的整数"}
    offset, problem = _strict_int_arg(params.get("offset"), 0)
    if problem is not None or offset is None or offset < 0:
        return {"ok": False, "error": "offset 必须是非负整数"}

    start = params.get("from")
    end = params.get("to")
    status = params.get("status")
    request_id = params.get("request_id")
    if request_id is not None:
        request_id = str(request_id)
    scope = (
        {"unrestricted": True}
        if not isinstance(ctx, dict) or not str(ctx.get("account_id") or "").strip()
        else main.bindings_module.scope_for_ctx(main, ctx)
    )
    try:
        result = usage_routes.query_usage_events(
            main,
            scope,
            hours=hours,
            start=str(start) if start else None,
            end=str(end) if end else None,
            org=str(params.get("org_id") or "").strip() or None,
            project=str(params.get("project_id") or "").strip() or None,
            subject=str(params.get("subject_id") or "").strip() or None,
            key=str(params.get("key_id") or "").strip() or None,
            model=str(params.get("model") or "").strip() or None,
            status=str(status) if status is not None and str(status) != "" else None,
            request_id=request_id,
            limit=limit,
            offset=offset,
        )
    except usage_routes.EventsQueryError as exc:
        return {"ok": False, "error": exc.detail}
    except sqlite3.Error as exc:
        return {"ok": False, "error": "用量库读不了（%s）" % type(exc).__name__}
    rows = result["rows"]
    out = {
        "ok": True,
        "events": rows,
        "total": result["total"],
        "failed": result["failed"],
        "rejected": result["rejected"],
        "tokens_in": result["tokens_in"],
        "tokens_out": result["tokens_out"],
        "limit": limit,
        "offset": offset,
        "returned": len(rows),
    }
    if not start and not end:
        out["window_hours"] = int(hours) if float(hours).is_integer() else hours
    return out


def tool_list_changes(args: dict, role: str | None = None) -> dict:
    """最近的变更记录（M9.1 / M9.10）：登记库审计 + 权限类账号审计合并，按当前角色可见范围裁剪。"""
    main = _admin()
    from server.auth.permissions import audit_filter_for

    try:
        limit = max(1, min(int(args.get("limit") or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    category = str(args.get("category") or "").strip() or None
    if category is not None and category not in main.CHANGE_CATEGORIES:
        return {"ok": False, "error": "未知的审计分类：" + category}
    try:
        rows = main._load_changes(limit, category, audit_filter_for(role))
    except Exception as exc:
        return {"ok": False, "error": "变更记录读不了（%s）" % type(exc).__name__}
    if not isinstance(rows, list):
        payload = {}
        try:
            payload = json.loads(rows.body)
        except Exception:
            payload = {}
        return {"ok": False, "error": "变更记录读不了（%s）" % (payload.get("error") or "登记库不可用")}
    items = []
    for row in rows:
        ops = row.get("ops")
        if ops is None:
            try:
                ops = json.loads(row.get("ops_json") or "[]")
            except ValueError:
                ops = []
        scope = row.get("scope")
        if isinstance(scope, str):
            scope = [item for item in scope.split(",") if item]
        changes = row.get("changes")
        if changes is None:
            try:
                changes = json.loads(row.get("changes_json") or "[]")
            except ValueError:
                changes = []
        change_id = row.get("change_id") or row.get("id")
        source = row.get("source") or ("admin_auth_events" if str(change_id or "").startswith("auth-") else "admin_changes")
        items.append(
            {
                "change_id": change_id,
                "category": row.get("category") or "config",
                "source": source,
                "scope": scope,
                "result": row.get("result"),
                "reason": row.get("reason"),
                "actor": row.get("actor"),
                "source_ip": row.get("source_ip"),
                "at": row.get("ts") or row.get("created_at"),
                "ops": [op.get("op") if isinstance(op, dict) else op for op in (ops or [])][:10],
                "detail": row.get("detail") or "",
                "changes": (changes or [])[:5],
            }
        )
    return {
        "ok": True,
        "category": category,
        "changes": items,
        "returned": len(items),
        "note": "完整审计角色能看到权限类账号审计；运维只看配置/重载，成本管理员只看价格/配额",
    }


def tool_mcp_governance(args: dict) -> dict:
    """MCP 桥接治理只读视图：当前策略、默认值与凭证元数据（不含明文/密文）。"""
    main = _admin()
    from server.core.mcp_policy import mcp_policy_payload

    try:
        return {"ok": True, **mcp_policy_payload(main.REGISTRY_DB)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "MCP 治理配置读不了（%s）" % type(exc).__name__}


def tool_routing_policy(args: dict) -> dict:
    """路由策略只读视图：当前设置、默认值与候选接入点（与页面 GET /api/routing-policy 同一来源）。"""
    main = _admin()
    from server.system.catalog_governance import (
        DEFAULT_CIRCUIT,
        DEFAULT_ROUTING_POLICY,
        DEFAULT_TIMING,
        routing_policy_payload,
    )

    try:
        payload = routing_policy_payload(main.REGISTRY_DB)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "路由策略读不了（%s）" % type(exc).__name__}
    return {
        "ok": True,
        **payload,
        "defaults": {
            "routing": dict(DEFAULT_ROUTING_POLICY),
            "timing": dict(DEFAULT_TIMING),
            "circuit": dict(DEFAULT_CIRCUIT),
        },
    }


def tool_list_circuits(args: dict) -> dict:
    """熔断器只读快照：每条线路的状态、连续失败、打开/冷却时间与最近失败时刻（M1.4 / 7.4）。"""
    body, err = _gateway_json("GET", "/admin/circuits")
    if err:
        return {"ok": False, "error": err}
    body = body if isinstance(body, dict) else {}
    circuits = []
    for item in body.get("circuits") or []:
        if not isinstance(item, dict):
            continue
        circuits.append(
            {
                "key": item.get("key"),
                "state": item.get("state"),
                "model_name": item.get("model_name"),
                "consecutive_failures": item.get("consecutive_failures"),
                "opened_at": item.get("opened_at"),
                "open_until": item.get("open_until"),
                "cooldown_remaining_ms": item.get("cooldown_remaining_ms"),
                "last_failure_at": item.get("last_failure_at"),
                "loaded": item.get("loaded"),
            }
        )
    config = body.get("config") if isinstance(body.get("config"), dict) else {}
    trimmed_config = {
        key: config.get(key)
        for key in ("failure_threshold", "open_cooldown_ms", "half_open_max_probes")
        if key in config
    }
    mcp_circuits = []
    for item in body.get("mcp_circuits") or []:
        if not isinstance(item, dict):
            continue
        mcp_circuits.append(
            {
                "key": item.get("key"),
                "state": item.get("state"),
                "consecutive_failures": item.get("consecutive_failures"),
                "consecutive_successes": item.get("consecutive_successes"),
                "half_open_in_flight": item.get("half_open_in_flight"),
                "opened_at": item.get("opened_at"),
                "open_until": item.get("open_until"),
                "cooldown_remaining_ms": item.get("cooldown_remaining_ms"),
                "last_failure_at": item.get("last_failure_at"),
                "loaded": item.get("loaded"),
            }
        )
    mcp_raw = body.get("mcp_config") if isinstance(body.get("mcp_config"), dict) else body.get("bridge_mcp_config")
    mcp_raw = mcp_raw if isinstance(mcp_raw, dict) else {}
    mcp_config = {
        key: mcp_raw.get(key)
        for key in (
            "failure_threshold",
            "open_cooldown_ms",
            "half_open_successes",
            "half_open_permits",
        )
        if key in mcp_raw
    }
    return {
        "ok": True,
        "circuits": circuits,
        "config": trimmed_config,
        "mcp_circuits": mcp_circuits,
        "mcp_config": mcp_config,
        "returned": len(circuits),
        "note": "熔断状态是网关进程内数据，重启清零；这里只读，不创建也不修改熔断器",
    }


def tool_list_backups(args: dict) -> dict:
    """数据库备份目录与最近备份清单（M0.7）：只读扫描，不读快照内容。"""
    main = _admin()
    try:
        limit = max(1, min(int(args.get("limit") or 10), 20))
    except (TypeError, ValueError):
        limit = 10
    try:
        scan = main.scan_backup_dirs(main.BACKUP_DIRS, limit=limit)
    except Exception as exc:
        return {"ok": False, "error": "备份目录读不了（%s）" % type(exc).__name__}
    directories = [
        {
            "path": row.get("path"),
            "exists": bool(row.get("exists")),
            "readable": bool(row.get("readable")),
            "error": row.get("error"),
        }
        for row in scan.get("dirs") or []
        if isinstance(row, dict)
    ]
    bundles = []
    for bundle in scan.get("bundles") or []:
        if not isinstance(bundle, dict):
            continue
        bundles.append(
            {
                "name": bundle.get("name"),
                "created_at": bundle.get("created_at"),
                "total_bytes": bundle.get("total_bytes"),
                "valid": bool(bundle.get("valid")),
                "error": bundle.get("error"),
                "locations": len(bundle.get("locations") or []),
                "stores": [
                    {"name": store.get("name"), "bytes": store.get("bytes")}
                    for store in (bundle.get("stores") or [])
                    if isinstance(store, dict)
                ],
            }
        )
    return {
        "ok": True,
        "dirs": directories,
        "bundles": bundles,
        "returned": len(bundles),
        "note": "恢复只在停机窗口走命令行 admin restore；不读快照内容，不返回明文",
    }


def tool_usage_timezone_status(args: dict) -> dict:
    """统计时区配置与日汇总实况：当前偏移、已生成偏移、是否需要重载并重算。"""
    main = _admin()
    try:
        raw = main.registry_day_offset_raw(main.REGISTRY_DB)
        offset = main.reporting_offset_minutes(main.REGISTRY_DB)
        stored = main.stored_day_offset(main.USAGE_DB)
        usage_ready = bool(main.USAGE_DB and Path(main.USAGE_DB).exists())
        effective_stored = stored if stored is not None else 0
        rebuild_required = bool(usage_ready and effective_stored != offset)
        from server.system import usage_rebuild

        rebuilding = usage_rebuild.is_rebuilding()
        if rebuilding:
            note = "日汇总正在重建，期间用量汇总查询不可用；完成后请重试查询"
        elif rebuild_required:
            note = usage_rebuild.RETRY_HINT
        else:
            note = "日汇总已按当前统计时区生成；如需按当前时区全量重算，可在系统信息页或对话里重试重建"
        return {
            "ok": True,
            "key": main.DAY_OFFSET_KEY,
            "value": main.normalize_offset(offset),
            "offset_minutes": offset,
            "label": main.offset_label(offset),
            "config_valid": raw is None or main.parse_offset_minutes(raw) is not None,
            "stored_offset_minutes": stored,
            "stored_label": main.offset_label(effective_stored),
            "usage_db_configured": usage_ready,
            "rebuild_required": rebuild_required,
            "rebuilding": rebuilding,
            "note": note,
        }
    except Exception as exc:
        return {"ok": False, "error": "统计时区读不了（%s）" % type(exc).__name__}


def tool_usage_health(args: dict) -> dict:
    """用量通道健康与容量（M0.6 / M13.4）：队列容量/排队/丢弃、写库耗时、用量库大小与重建设置。"""
    main = _admin()
    body, err = _gateway_json("GET", "/admin/usage-health")
    if err:
        kind = "disabled" if "令牌" in err else "unreachable"
        gateway = {"ok": False, "kind": kind, "detail": err}
    else:
        gateway = _normalize_usage_health(body)
    try:
        usage_db = main.usage_db_health(main.USAGE_DB)
    except Exception as exc:
        return {"ok": False, "error": "用量库信息读不了（%s）" % type(exc).__name__}
    return {
        "ok": True,
        "gateway": gateway,
        "usage_db": usage_db,
        "note": "丢弃事件或缺失模型计数大于 0 代表账目缺口；队列为进程内瞬时值，重启清零",
    }


def tool_list_accounts(args: dict) -> dict:
    """账号清单：类型、角色、状态、是否须改密、最近登录；不含密码哈希与邀请令牌。"""
    main = _admin()
    store = main._get_auth_store()
    perm = main._get_permission_store()
    if store is None or perm is None:
        return {"ok": False, "error": "管理库未配置或不可读"}
    try:
        accounts = store.list_accounts()
        roles = perm.role_map()
    except Exception as exc:
        return {"ok": False, "error": "账号读不了（%s）" % type(exc).__name__}
    items = []
    for item in accounts:
        items.append(
            {
                "id": item.get("id"),
                "kind": item.get("kind"),
                "login_name": item.get("login_name"),
                "display_name": item.get("display_name"),
                "role": roles.get(item.get("id")),
                "status": item.get("status"),
                "must_change_password": bool(item.get("must_change_password")),
                "created_at": item.get("created_at"),
                "last_login_at": item.get("last_login_at"),
                "disabled_at": item.get("disabled_at"),
            }
        )
    return {
        "ok": True,
        "accounts": items,
        "returned": len(items),
        "note": "不含密码哈希与邀请令牌；外部账号无角色",
    }


def tool_list_permission_matrix(args: dict) -> dict:
    """只读权限矩阵：按 permissions.py 的 ACTIONS × 当前角色规则（M14.2）。"""
    main = _admin()
    try:
        payload = main.matrix_payload()
    except Exception as exc:
        return {"ok": False, "error": "权限矩阵读不了（%s）" % type(exc).__name__}
    return {
        "ok": True,
        "roles": payload.get("roles") or [],
        "actions": payload.get("actions") or [],
        "note": "只读展示；实际判定始终按矩阵与默认拒绝执行",
    }


def tool_list_auth_events(args: dict, role: str | None = None) -> dict:
    """认证与账号审计事件（登录、会话、账号与权限变更）；只对完整审计角色开放。"""
    main = _admin()
    from server.auth.permissions import audit_filter_for

    if audit_filter_for(role) is not None:
        return {"ok": False, "error": "当前角色没有完整账号审计权限（部分审计只覆盖变更记录）"}
    store = main._get_auth_store()
    if store is None:
        return {"ok": False, "error": "管理库未配置或不可读"}
    try:
        limit = max(1, min(int(args.get("limit") or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    event = str(args.get("event") or "").strip() or None
    account_id = str(args.get("account_id") or "").strip() or None
    try:
        rows = store.list_auth_events(limit=limit, event=event, account_id=account_id)
    except Exception as exc:
        return {"ok": False, "error": "账号审计读不了（%s）" % type(exc).__name__}
    items = []
    for row in rows:
        items.append(
            {
                "id": row.get("id"),
                "ts": row.get("ts"),
                "event": row.get("event"),
                "actor_id": row.get("actor_id"),
                "target_account_id": row.get("target_account_id"),
                "login_name": row.get("login_name"),
                "source_ip": row.get("source_ip"),
                "method": row.get("method"),
                "result": row.get("result"),
                "detail": row.get("detail"),
            }
        )
    return {
        "ok": True,
        "events": items,
        "returned": len(items),
        "note": "含登录/会话/账号与权限事件；不返回密码与令牌明文",
    }



# ─── 入驻 / SSO / 模型目录 / 被拒请求只读工具（#122） ──────────────────────


def _onboarding_store():
    from server.onboarding import mail

    main = _admin()
    try:
        raw = main._get_auth_store()
    except Exception:  # noqa: BLE001
        raw = None
    return mail.onboarding_store_for(raw, getattr(main, "ADMIN_DB", None))


def tool_onboarding_mail_settings(args: dict, ctx: dict | None = None) -> dict:
    """平台入驻系统邮件配置：启用、SMTP 主机端口、发件与回复地址、授权码是否已配置；不含密码与密文。"""
    from server.onboarding import mail_routes

    store = _onboarding_store()
    if store is None:
        return {"ok": False, "error": "管理库未配置或不可读"}
    try:
        return {"ok": True, **mail_routes._public_settings(store)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取邮件配置失败（%s）" % type(exc).__name__}


def tool_list_onboarding_templates(args: dict, ctx: dict | None = None) -> dict:
    """平台入驻邮件模板：列表只给主题、版本、更新人与正文字数；指定模板键才返回主题与正文。"""
    from server.onboarding import mail_routes, templates as onboarding_templates
    from server.onboarding.store import TEMPLATE_KEYS

    store = _onboarding_store()
    if store is None:
        return {"ok": False, "error": "管理库未配置或不可读"}
    template_key = str((args or {}).get("template_key") or "").strip()
    try:
        onboarding_templates.init_default_templates(store, actor="system")
        if template_key:
            if template_key not in TEMPLATE_KEYS:
                return {"ok": False, "error": "模板键无效：" + template_key}
            record = store.get_mail_template(template_key)
            if record is None:
                return {"ok": False, "error": "模板不存在：" + template_key}
            return {"ok": True, **mail_routes._template_payload(record)}
        rows = store.list_mail_templates()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取邮件模板失败（%s）" % type(exc).__name__}
    items = [
        {
            "template_key": row.get("template_key"),
            "subject": row.get("subject"),
            "version": row.get("version"),
            "updated_by": row.get("updated_by"),
            "updated_at": row.get("updated_at"),
            "html_length": len(row.get("html_body") or ""),
            "text_length": len(row.get("text_body") or ""),
        }
        for row in rows
    ]
    return {"ok": True, "templates": items}


def tool_onboarding_policy(args: dict, ctx: dict | None = None) -> dict:
    """平台入驻默认开通策略：自助注册开关、允许域名、默认账号类型与角色、默认组织/团队/项目/模型、校验与公共域名提醒。"""
    from server.onboarding import routes as onboarding_routes

    main = _admin()
    store = _onboarding_store()
    if store is None:
        return {"ok": False, "error": "管理库未配置或不可读"}
    try:
        policy = store.get_onboarding_policy()
        payload = onboarding_routes._policy_payload(main, policy)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取入驻策略失败（%s）" % type(exc).__name__}
    return {"ok": True, **payload}


def tool_list_onboarding_deliveries(args: dict, ctx: dict | None = None) -> dict:
    """平台入驻邮件投递记录：可按状态（failed 失败 / pending 待重试）、邮件类型与关联对象筛选。"""
    from server.onboarding import mail_routes
    from server.onboarding.store import MAIL_STATUSES, MAIL_TYPES

    store = _onboarding_store()
    if store is None:
        return {"ok": False, "error": "管理库未配置或不可读"}
    args = args or {}
    status = str(args.get("status") or "").strip() or None
    if status is not None and status not in MAIL_STATUSES:
        return {"ok": False, "error": "投递状态无效"}
    mail_type = str(args.get("mail_type") or "").strip() or None
    if mail_type is not None and mail_type not in MAIL_TYPES:
        return {"ok": False, "error": "邮件类型无效"}
    related_kind = str(args.get("related_kind") or "").strip() or None
    related_id = str(args.get("related_id") or "").strip() or None
    raw_limit = args.get("limit")
    if raw_limit in (None, ""):
        limit = 100
    elif isinstance(raw_limit, bool):
        return {"ok": False, "error": "limit 参数无效"}
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return {"ok": False, "error": "limit 参数无效"}
    if limit < 1:
        return {"ok": False, "error": "limit 必须在 1–500"}
    limit = min(limit, 500)
    try:
        rows = store.list_mail_deliveries(
            mail_type=mail_type,
            status=status,
            related_kind=related_kind,
            related_id=related_id,
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取投递记录失败（%s）" % type(exc).__name__}
    items = [mail_routes._public_delivery(row) for row in rows]
    return {"ok": True, "deliveries": items, "returned": len(items)}


def tool_list_sso_providers(args: dict, ctx: dict | None = None) -> dict:
    """已启用的单点登录（SSO）提供商公开信息：提供商编号、显示名与图标；不含客户端标识、密钥或授权地址。"""
    from server.onboarding import sso_routes

    try:
        registry = sso_routes.get_sso_registry()
        providers = [
            {
                "provider_id": item.provider_id,
                "display_name": item.display_name,
                "icon": item.icon,
            }
            for item in registry.public_providers()
        ]
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取 SSO 提供商失败（%s）" % type(exc).__name__}
    return {"ok": True, "providers": providers}


def tool_list_sso_identities(args: dict, ctx: dict | None = None) -> dict:
    """外部身份绑定：默认查当前账号；传 account_id 查指定账号（需账号读取权限）。"""
    from server.auth.permissions import evaluate
    from server.onboarding import sso

    main = _admin()
    context = ctx if isinstance(ctx, dict) else {}
    own_id = str(context.get("account_id") or "").strip() or None
    requested = str((args or {}).get("account_id") or "").strip() or None
    target_id = requested or own_id
    if not target_id:
        return {"ok": False, "error": "缺少会话账号上下文"}
    if requested and requested != own_id:
        role = context.get("role") or main._role_of(own_id)
        if not evaluate(str(role) if role else None, "account.read").allowed:
            return {"ok": False, "error": "当前账号没有该工具权限"}
    store = _onboarding_store()
    if store is None:
        return {"ok": False, "error": "管理库未配置或不可读"}
    try:
        if target_id != own_id:
            store.get_account(target_id)
        identities = sso.list_sso_identities(store, target_id)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取外部身份绑定失败（%s）" % type(exc).__name__}
    return {"ok": True, "identities": identities}


def tool_list_catalog_models(args: dict, ctx: dict | None = None) -> dict:
    """门户对外模型目录：仅已发布且对当前账号可见的模型，含上下文与输出上限、上线状态与对外单价说明；不含成本价、路由与凭证。"""
    from server.system import catalog_governance

    main = _admin()
    model_id = str((args or {}).get("model_id") or "").strip() or None
    try:
        payload = catalog_governance.query_catalog_models(
            main, ctx if isinstance(ctx, dict) else {}, model_id=model_id,
        )
    except catalog_governance.QueryRejected as exc:
        body = exc.body or {}
        return {"ok": False, "error": str(body.get("message") or body.get("error") or "查询失败")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取模型目录失败（%s）" % type(exc).__name__}
    return {"ok": True, **payload}


def tool_list_denied_requests(args: dict, ctx: dict | None = None) -> dict:
    """最近被拒请求：按当前角色范围裁剪（成本管理员只看配额与限流原因），可按状态码、原因与条数过滤；不含请求体与明文密钥。"""
    from server.system import catalog_governance

    main = _admin()
    args = args or {}
    status_code = args.get("status_code")
    if status_code in (None, ""):
        status_code = None
    else:
        if isinstance(status_code, bool):
            return {"ok": False, "error": "status_code 参数无效"}
        try:
            status_code = int(status_code)
        except (TypeError, ValueError):
            return {"ok": False, "error": "status_code 参数无效"}
    reason = str(args.get("reason") or "").strip() or None
    raw_limit = args.get("limit")
    if raw_limit in (None, ""):
        limit = 100
    elif isinstance(raw_limit, bool):
        return {"ok": False, "error": "limit 参数无效"}
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return {"ok": False, "error": "limit 参数无效"}
    try:
        payload = catalog_governance.query_denied_requests(
            main,
            ctx if isinstance(ctx, dict) else {},
            status_code=status_code,
            reason=reason,
            limit=limit,
        )
    except catalog_governance.QueryRejected as exc:
        body = exc.body or {}
        return {"ok": False, "error": str(body.get("message") or body.get("detail") or body.get("error") or "查询失败")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取被拒请求失败（%s）" % type(exc).__name__}
    return {"ok": True, **payload}


# ─── 声明表（唯一来源） ────────────────────────────────────────────────────

def tool_list_quotas(args: dict) -> dict:
    """V1.2 配额与限流策略 + 当前周期用量（只读）。"""
    from server.system import catalog_governance as catalog_governance

    main = _admin()
    try:
        policies = catalog_governance.read_quotas(main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取配额失败：" + type(exc).__name__}
    migration_note = catalog_governance.team_member_migration_note(main.KEYS_DB)
    if migration_note:
        policies = [item for item in policies if str(item.get("scope_kind") or "") != "team_member"]
    rows = [
        {
            "scope_kind": item.get("scope_kind"),
            "scope_id": item.get("scope_id"),
            "period": item.get("period"),
            "max_requests": item.get("max_requests"),
            "max_tokens": item.get("max_tokens"),
            "max_amount_micros": item.get("max_amount_micros"),
            "rpm": item.get("rpm"),
            "tpm": item.get("tpm"),
            "concurrency": item.get("concurrency"),
            "limit_mode": item.get("limit_mode"),
            "overage_action": item.get("overage_action"),
            "used_percent": item.get("used_percent"),
            "remaining": item.get("remaining"),
            "over_by": item.get("over_by"),
            "usage": item.get("usage"),
        }
        for item in policies
    ]
    note = "配额计数为进程内近似值，结算以用量事件为准"
    if migration_note:
        note += "；" + migration_note
    return {"ok": True, "policies": rows, "note": note}


def tool_list_alerts(args: dict) -> dict:
    """V1.2 告警规则与最近告警事件（只读，不评估、不发送通知）。

    与 /api/alerts 共用同一批投影与摘要；渠道只保留环境变量名与头名称，不返回值。
    """
    main = _admin()
    from server.system import alerts as system_alerts

    params = args if isinstance(args, dict) else {}
    try:
        limit = max(1, min(int(params.get("limit")), 50))
    except (TypeError, ValueError):
        limit = 20
    rule_id = str(params.get("rule_id") or "").strip() or None
    kind = str(params.get("kind") or "").strip() or None
    if not main.ADMIN_DB or not Path(main.ADMIN_DB).exists():
        return {
            "ok": True,
            "rules": [],
            "events": [],
            "channels": [],
            "silences": [],
            "note": "管理库未配置",
        }
    try:
        conn = _ro(main.ADMIN_DB)
        try:
            rules = system_alerts._load_rules(conn)
            events = system_alerts._load_events(conn, limit, rule_id=rule_id, kind=kind)
            try:
                channels = system_alerts._load_channels(conn)
            except sqlite3.Error:
                channels = []
            try:
                silences = system_alerts._load_silences(conn)
            except sqlite3.Error:
                silences = []
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        return {
            "ok": True,
            "rules": [],
            "events": [],
            "channels": [],
            "silences": [],
            "note": "告警表尚未就绪",
        }
    return {"ok": True, "rules": rules, "events": events, "channels": channels, "silences": silences}


def tool_list_model_groups(args: dict) -> dict:
    """V1.2 模型组属性与对外发布矩阵（只读）。"""
    from server.system import catalog_governance as catalog_governance

    main = _admin()
    try:
        groups = catalog_governance.read_model_groups(main.REGISTRY_DB)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "读取模型组失败：" + type(exc).__name__}
    rows = [
        {
            "id": item.get("id"),
            "display_name": item.get("display_name"),
            "published": bool(item.get("published", True)),
            "visibility_mode": item.get("visibility_mode"),
            "visible_orgs": item.get("visible_orgs"),
            "sort_strategy": item.get("sort_strategy"),
            "endpoint_count": item.get("endpoint_count"),
        }
        for item in groups[0:200]
    ]
    return {"ok": True, "model_groups": rows}


READ_TOOLS = [
    {
        "name": "gateway_status",
        "summary": "网关存活、版本、构建提交号、启动时间、运行时长，以及「库改过、网关还没重载」与否。问「网关现在什么状态」「要重载吗」时用。",
        "properties": {},
        "required": [],
        "handler": tool_gateway_status,
    },
    {
        "name": "runtime_config",
        "summary": "列出网关读取的配置项与「已配置 / 未配置」，永不返回值。问「缺哪个环境变量」时用。",
        "properties": {},
        "required": [],
        "handler": tool_runtime_config,
    },
    {
        "name": "schema_status",
        "summary": "三个库的形状是否齐全、缺哪些表列、最近一次迁移时间。问「库结构对不对」「迁移到哪一版」时用。",
        "properties": {},
        "required": [],
        "handler": tool_schema_status,
    },
    {
        "name": "list_organizations",
        "summary": "组织目录：类型（内部 / 外部）、启停、成员与密钥数（合计与启用中）、团队数、项目数、近 30 天调用量与配额余量；按当前角色范围裁剪。",
        "properties": {},
        "required": [],
        "handler": tool_list_organizations,
    },
    {
        "name": "organization_detail",
        "summary": "单个组织全貌：组织信息与模型上限、成员/团队/项目/密钥概览、近 30 天调用量、近 7 天趋势与配额余量；不含联系人、时间线与密钥凭据。",
        "properties": {
            "id": {"type": "string", "description": "组织编号"},
        },
        "required": ["id"],
        "handler": tool_organization_detail,
    },
    {
        "name": "list_users",
        "summary": "内部用户清单：登录名、展示名、类型（内部 / 外部）、启停与状态、所属组织/团队编号、名下密钥数；可按组织、团队、状态或关键词过滤。",
        "properties": {
            "org": {"type": "string", "description": "只看这个组织下的用户"},
            "team": {"type": "string", "description": "只看这个团队下的用户"},
            "status": {"type": "string", "enum": ["invited", "active", "disabled"], "description": "只看某种用户状态"},
            "q": {"type": "string", "description": "按编号、登录名或展示名模糊搜索"},
        },
        "required": [],
        "handler": tool_list_users,
    },
    {
        "name": "list_teams",
        "summary": "团队清单：所属组织可读名、名称与别名、启停、模型名单，以及可见的成员、项目与密钥数量；可按组织、成员编号或关键词过滤。",
        "properties": {
            "org": {"type": "string", "description": "只看这个组织下的团队"},
            "member": {"type": "string", "description": "只看该成员编号所在的团队（含停用成员关系）"},
            "q": {"type": "string", "description": "按编号、名称或别名模糊搜索"},
        },
        "required": [],
        "handler": tool_list_teams,
    },
    {
        "name": "team_detail",
        "summary": "团队详情：基础信息、所属组织可读名、成员（角色、启用、花费与预算余量）、可见项目与脱敏团队密钥；不存在与无权查看统一返回未找到。",
        "properties": {
            "team_id": {"type": "string", "description": "团队编号"},
        },
        "required": ["team_id"],
        "handler": tool_team_detail,
    },
    {
        "name": "list_projects",
        "summary": "项目清单：所属团队与组织、名称与别名、启停、模型名单与密钥数量；可按团队或关键词过滤。",
        "properties": {
            "team": {"type": "string", "description": "只看这个团队下的项目"},
            "q": {"type": "string", "description": "按编号、名称或别名模糊搜索"},
        },
        "required": [],
        "handler": tool_list_projects,
    },
    {
        "name": "list_agents",
        "summary": "Agent 清单：名称、启停、隔离开关与名下密钥数量；可按关键词过滤。",
        "properties": {
            "q": {"type": "string", "description": "按编号或名称模糊搜索"},
        },
        "required": [],
        "handler": tool_list_agents,
    },
    {
        "name": "list_dictionary",
        "summary": "归属字典条目：应用 / 工具的编号、名称、启用状态与默认密钥引用数；可按 kind 过滤。",
        "properties": {
            "kind": {
                "type": "string",
                "enum": ["application", "tool"],
                "description": "只看某一类；不给就全列",
            }
        },
        "required": [],
        "handler": tool_list_dictionary,
    },
    {
        "name": "list_prices",
        "summary": "模型价格表：各价格条目的版本、模型、服务商、协议面、原币币种、输入/输出/缓存读取/缓存写入单价（整数最小货币单位 1e-6 / 百万 token）、生效期与状态；可按 id 或模型名过滤。",
        "properties": {
            "id": {"type": "string", "description": "只看这个价格条目编号；不给就全列"},
            "model": {"type": "string", "description": "只看这个模型名的条目；不给就全列"},
        },
        "required": [],
        "handler": tool_list_prices,
    },
    {
        "name": "list_model_aliases",
        "summary": "模型别名（M3.4）：别名到实际模型与计价模型的三段映射、启停状态、备注与更新时间；可按别名精确过滤。",
        "properties": {
            "alias": {"type": "string", "description": "只看这个别名；不给就全列"},
        },
        "required": [],
        "handler": tool_list_model_aliases,
    },
    {
        "name": "list_endpoint_price_bindings",
        "summary": "接入点价格绑定（M2.7）：接入点编号绑定的价格条目、登记库里的服务商 / 模型 / 协议面、绑定价格摘要与备注；可按接入点编号过滤。",
        "properties": {
            "endpoint_id": {"type": "string", "description": "只看这个接入点的绑定；不给就全列"},
        },
        "required": [],
        "handler": tool_list_endpoint_price_bindings,
    },
    {
        "name": "list_price_rules",
        "summary": "计价规则集：各规则条目的版本、模型、服务商、协议面、币种、定价模型类型（rule_set 或原语名）、基础价格条目、生效期、状态与规则 JSON；可按 id / 模型名 / 服务商过滤。",
        "properties": {
            "id": {"type": "string", "description": "只看这个规则条目编号；不给就全列"},
            "model": {"type": "string", "description": "只看这个模型名的规则条目；不给就全列"},
            "provider_id": {"type": "string", "description": "只看这个服务商编号；不给就全列"},
        },
        "required": [],
        "handler": tool_list_price_rules,
    },
    {
        "name": "list_official_price_drafts",
        "summary": "官方计价草案：按接入方、模型与可选协议面/币种匹配内置官方计价模板，返回建议新建或递增的价格与规则版本、费率摘要、来源、待核对项与未建模条款；只读，不写库。",
        "properties": {
            "provider_id": {"type": "string", "description": "接入方 / 服务商编号，例如 deepseek"},
            "model": {"type": "string", "description": "客户端模型名，例如 deepseek-flash"},
            "preset_id": {"type": "string", "description": "接入方模板键（可选）；不给按登记库 type 与 provider_id 推断"},
            "native_format": {
                "type": "string",
                "enum": list(pricing_service.ALLOWED_FORMATS),
                "description": "协议面（可选）；不给按模板条目自身协议面",
            },
            "currency": {"type": "string", "enum": list(pricing_service.PRICE_CURRENCIES), "description": "币种（可选）"},
        },
        "required": ["provider_id", "model"],
        "handler": tool_list_official_price_drafts,
    },
    {
        "name": "list_provider_fees",
        "summary": "平台费与 BYOK 费：各费用条目的版本、名称、类型（platform_fee / byok_fee）、基数（充值金额 / 推理刊例成本 / BYOK 推理成本 / 月小计）、币种、条件 JSON、效果 JSON（百分比 / 固定费 / 最低额 / 上限 / 免额 / 周期）、收费去向、生效期与状态；可按 id / provider_id / fee_type 过滤。",
        "properties": {
            "id": {"type": "string", "description": "只看这个费用条目编号；不给就全列"},
            "provider_id": {"type": "string", "description": "只看这个服务商编号；不给就全列"},
            "fee_type": {
                "type": "string",
                "enum": ["platform_fee", "byok_fee"],
                "description": "只看某一类：platform_fee 平台费 / byok_fee BYOK 费；不给就全列",
            },
        },
        "required": [],
        "handler": tool_list_provider_fees,
    },
    {
        "name": "list_credit_packs",
        "summary": "平台积分账本与积分包目录：各条目版本、名称、类型（pack 固定积分包 / balance_topup 充值余额 / extra_usage 额外用量）、币种、价格与面额、有效期、购买限制、资格、应用（优先级 / 超包豁免 / 自动扣款）与退款配置、生效期和状态；可按 id / provider_id / kind 过滤。属于平台积分账本口径，不是上游接入方账户余额或套餐额度。",
        "properties": {
            "id": {"type": "string", "description": "只看这个积分包条目编号；不给就全列"},
            "provider_id": {"type": "string", "description": "只看这个服务商编号；不给就全列"},
            "kind": {
                "type": "string",
                "enum": ["pack", "balance_topup", "extra_usage"],
                "description": "只看某一类；不给就全列",
            },
        },
        "required": [],
        "handler": tool_list_credit_packs,
    },
    {
        "name": "list_billing_plans",
        "summary": "订阅套餐与持有：套餐条目的版本、产品线、档位、币种、价格（周期 / 期限价 / 买赠）、额度池与模型分组、抵扣规则（按接口价 / 按次 / 系数与 CEL）、限速与席位、超限路径与密钥隔离、生效期和状态；可选择同时列出套餐持有实例并按生效状态过滤。",
        "properties": {
            "id": {"type": "string", "description": "只看这个套餐条目编号；不给就全列"},
            "provider_id": {"type": "string", "description": "只看这个服务商编号；不给就全列"},
            "product_line": {"type": "string", "description": "只看某个产品线，例如 kimi_code / glm_coding / minimax_m_plan"},
            "holdings": {"type": "boolean", "description": "为 true 时同时列出套餐持有实例"},
            "state": {"type": "string", "enum": ["active", "scheduled", "expired", "cancelled", "invalid"], "description": "只看某种生效状态的持有实例（需配合 holdings=true）"},
        },
        "required": [],
        "handler": tool_list_billing_plans,
    },
    {
        "name": "list_subscription_templates",
        "summary": "订阅方案模板目录：厂商（智谱 Coding Plan / Kimi Code / MiniMax M Plan）→ 周期（连续包月 / 包季 / 包年）→ 档位的官方模板，含价格与折扣、额度池、抵扣规则、限速与模型白名单，以及未建模条款；可按 preset_id 或 model 过滤。问「有哪些订阅档位 / 智谱多少钱」时用。",
        "properties": {
            "preset_id": {"type": "string", "description": "只看这个厂商模板键，例如 zhipu-coding / moonshot / minimax"},
            "model": {"type": "string", "description": "只看覆盖这个模型的模板"},
        },
        "required": [],
        "handler": tool_list_subscription_templates,
    },
    {
        "name": "list_subscriptions",
        "summary": "订阅实例清单：套餐与版本、周期起止、支付金额、生效状态（active / scheduled / expired / cancelled / invalid）、接入绑定与模型白名单；可传 id 查单个订阅，或按 preset_id / provider_id / product_line / model / state 过滤。",
        "properties": {
            "id": {"type": "string", "description": "只看这个订阅编号（不传就列全部）"},
            "preset_id": {"type": "string", "description": "只看某个厂商模板键，例如 zhipu-coding / moonshot / minimax"},
            "provider_id": {"type": "string", "description": "只看这个接入方编号"},
            "product_line": {"type": "string", "description": "只看某个产品线，例如 glm_coding / kimi_code / minimax_m_plan"},
            "model": {"type": "string", "description": "只看覆盖这个模型的订阅"},
            "state": {"type": "string", "enum": ["active", "scheduled", "expired", "cancelled", "invalid"], "description": "只看某种生效状态的订阅"},
        },
        "required": [],
        "handler": tool_list_subscriptions,
    },
    {
        "name": "list_subscription_costs",
        "summary": "订阅成本分摊：账期列表、订阅账单（手工确认或自动摊销）、按组织 / 项目 / 模型 / 密钥的用量评级与分摊明细、未分摊与未评级汇总、参考单价。view 可选 overview（默认，汇总四类）/ periods / bills / allocation；period 为 YYYY-MM（默认当月）。",
        "properties": {
            "period": {"type": "string", "description": "账期 YYYY-MM，不给就用当月"},
            "view": {"type": "string", "enum": ["overview", "periods", "bills", "allocation"], "description": "看哪一块；默认 overview"},
            "group_by": {"type": "string", "enum": ["org", "project", "model", "key"], "description": "分摊明细的分组维度，默认 org"},
        },
        "required": [],
        "handler": tool_list_subscription_costs,
    },
    {
        "name": "list_change_proposals",
        "summary": "上游动态跟踪提案清单：状态（pending / applying / applied / rejected / ignored / stale）、变化类型、接入方、摘要、生效期、合并次数、证据链接与决定理由。只读，不返回整页原文。",
        "properties": {
            "status": {"type": "string", "enum": ["pending", "applying", "applied", "rejected", "ignored", "stale"], "description": "只看某种状态的提案"},
            "change_type": {"type": "string", "enum": ["price", "rule", "billing_plan", "credit_pack", "provider_fee", "model", "other"], "description": "只看某种变化类型"},
            "provider_id": {"type": "string", "description": "只看这个接入方编号"},
            "limit": {"type": "integer", "description": "最多返回几条，默认 20，最多 100"},
        },
        "required": [],
        "handler": tool_list_change_proposals,
    },
    {
        "name": "tracking_status",
        "summary": "上游动态跟踪状态只读摘要：待处理提案统计与最新几条（含来源链接与生效期）、最近一次运行、启用来源与最近失败来源摘要。只读，不返回原文快照、整页内容或原始拟改字段，也不触发抓取。",
        "properties": {
            "latest": {"type": "integer", "description": "最新待处理提案返回几条，默认 5，最多 20"},
        },
        "required": [],
        "handler": tool_tracking_status,
    },
    {
        "name": "list_tracking_sources",
        "summary": "上游动态跟踪来源清单：各接入方已登记来源的类型、启停、来源（模板或管理面覆盖）、最近检查时间、HTTP 状态与失败摘要。只读，不触发抓取，不返回页面原文。",
        "properties": {
            "provider_id": {"type": "string", "description": "只看这个接入方的来源"},
        },
        "required": [],
        "handler": tool_list_tracking_sources,
    },
    {
        "name": "list_tracking_runs",
        "summary": "上游动态跟踪最近运行记录：触发方式、状态、接入方 / 来源 / 变化 / 失败计数、错误摘要与失败项。只读，不返回原文快照。",
        "properties": {
            "limit": {"type": "integer", "description": "最多返回几条运行，默认 10，最多 20"},
        },
        "required": [],
        "handler": tool_list_tracking_runs,
    },
    {
        "name": "list_provider_balances",
        "summary": "上游余额与套餐额度最新快照与摘要：各接入方模板支持状态、最近成功查询时间、余额项（剩余 / 已用 / 总额 / 币种）与套餐额度池，以及单接入方摘要文案、关注项与顶层概览计数（已查询 / 余额不足 / 额度 ≥80% / 失败）。查询时读取最新快照；对查询范围内缺失或超过 5 分钟的支持类接入方按页面同一规则自动刷新一次并重读，不提供强制刷新参数。以上为上游接入方账户余额与套餐额度，不是网关本地配额、平台积分账本或估算花费。",
        "properties": {
            "provider_ids": {
                "type": "string",
                "description": "可选：接入方编号，多个用英文逗号分隔",
            },
        },
        "required": [],
        "handler": tool_list_provider_balances,
    },
    {
        "name": "query_provider_balance",
        "summary": "查询单个接入方的上游余额与套餐额度，与页面「查询余额」及「刷新」同一链路；支持时返回余额项、套餐额度池、抓取时间与缓存标记，不支持时返回原因，失败时返回可读原因。",
        "properties": {
            "provider_id": {"type": "string", "description": "接入方编号"},
            "refresh": {"type": "boolean", "description": "可选：是否强制刷新、绕过网关 30 秒缓存；默认 false"},
        },
        "required": ["provider_id"],
        "handler": tool_query_provider_balance,
    },
    {
        "name": "query_provider_balances",
        "summary": "批量查询接入方的上游余额与套餐额度（全部或指定接入方），与页面「查询全部余额」同一链路；可强制刷新，不支持类直接标记不支持且不调用上游，部分失败不影响其他项，返回逐项结果与汇总计数。",
        "properties": {
            "provider_ids": {
                "type": "string",
                "description": "可选：接入方编号，多个用英文逗号分隔（也接受编号数组）；省略为登记库全部，最多 100 个",
            },
            "refresh": {"type": "boolean", "description": "可选：是否强制刷新、绕过网关 30 秒缓存；默认 false"},
        },
        "required": [],
        "handler": tool_query_provider_balances,
    },
    {
        "name": "list_provider_balance_history",
        "summary": "指定接入方最近 7 / 30 / 90 天的上游余额与套餐额度历史快照和趋势：按时间倒序返回成功 / 失败快照与余额 / 额度趋势序列，与接入方详情的余额历史一致。只读，不调上游余额接口、不触发刷新、不写快照。",
        "properties": {
            "provider_id": {"type": "string", "description": "接入方编号"},
            "range": {
                "type": "string",
                "enum": ["7d", "30d", "90d"],
                "description": "查询范围，默认 30d",
            },
            "limit": {"type": "integer", "description": "最多返回几条快照，默认 200，范围 1-500"},
        },
        "required": ["provider_id"],
        "handler": tool_list_provider_balance_history,
    },


    {
        "name": "list_providers",
        "summary": "接入方清单：名称、凭证变量名、启停。只有变量名，没有凭证值。",
        "properties": {},
        "required": [],
        "handler": tool_list_providers,
    },
    {
        "name": "list_endpoints",
        "summary": "接入点清单：协议面、上游模型、优先级、启停、上下文与输出上限、输入模态、思考档位。可按模型或接入方过滤。",
        "properties": {
            "model_name": {"type": "string", "description": "客户端模型名"},
            "provider_id": {"type": "string", "description": "接入方编号"},
        },
        "required": [],
        "handler": tool_list_endpoints,
    },
    {
        "name": "routes_for_model",
        "summary": "网关已加载的选路顺序：这个模型按什么顺序试哪些接入点；不给模型名就列出全部模型组。",
        "properties": {"model": {"type": "string", "description": "客户端模型名；不给就全部"}},
        "required": [],
        "handler": tool_routes_for_model,
    },
    {
        "name": "preview_route",
        "summary": "只读选路预演：按模型、组织、入口协议与可选密钥归属，返回会命中的接入点、原因与各候选状态/被排除原因（与治理页选路预演同口径，基于网关已加载快照，不发真实请求、不写库）。",
        "properties": {
            "model": {"type": "string", "description": "客户端模型名"},
            "org_id": {"type": "string", "description": "组织编号（可选）"},
            "entry_format": {
                "type": "string",
                "enum": ["anthropic_messages", "openai_chat", "openai_responses"],
                "description": "入口协议，默认 anthropic_messages",
            },
            "key_id": {"type": "string", "description": "虚拟密钥编号（可选，用于解析归属与允许模型）"},
        },
        "required": ["model"],
        "handler": tool_preview_route,
    },
    {
        "name": "list_keys",
        "summary": "虚拟密钥清单：脱敏前缀、归属类型（个人 / 团队成员 / 团队 / 服务账号 / Agent）与归属对象（用户、团队、项目、Agent、组织）、默认归属（默认项目 / 默认应用 / 默认工具；请求未声明归属时回退使用）、状态、近况、创建时间、别名、备注、到期；可按归属类型与用户、团队、组织、项目、Agent、服务账号筛选（组合同时满足）。不含哈希与明文。最多返回 50 条，结果可能不完整，请回虚拟密钥页面核对完整列表。",
        "properties": {
            "status": {
                "type": "string",
                "enum": list(KEY_STATUSES),
                "description": "只看某种状态；不给就全列，非法值拒绝",
            },
            "type": {
                "type": "string",
                "enum": ["personal", "team_member", "team", "service_account", "agent"],
                "description": "归属类型：personal / team_member / team / service_account / agent",
            },
            "service_account": {
                "type": "string",
                "enum": ["true", "false"],
                "description": "是否服务账号密钥：true 只看服务账号，false 排除服务账号；不给就全列",
            },
            "user": {"type": "string", "description": "按用户编号精确筛选"},
            "team": {"type": "string", "description": "按团队编号精确筛选"},
            "org": {"type": "string", "description": "按组织编号精确筛选（密钥组织缺省取团队组织）"},
            "project": {"type": "string", "description": "按项目编号精确筛选（含默认项目回退）"},
            "agent": {"type": "string", "description": "按 Agent 编号精确筛选"},
        },
        "required": [],
        "handler": tool_list_keys,
    },
    {
        "name": "usage_summary",
        "summary": "按统计时区自然日汇总本地用量与估算花费（调用数与令牌），可按日期 / 组织 / 项目 / 应用 / 密钥 / 用户 / 团队 / Agent / 模型 / 服务商分组。属于网关本地口径，不是上游接入方账户余额或套餐额度。",
        "properties": {
            "window_days": {"type": "integer", "description": "最近多少个自然日（含今日，按统计时区），默认 1，最多 366"},
            "window_hours": {"type": "integer", "description": "兼容旧参数：按小时换算成天数（最多 720 小时）"},
            "group_by": {"type": "string", "enum": ["day", "org", "project", "application", "key", "user", "team", "agent", "model", "provider"], "description": "分组维度，默认 org"},
        },
        "required": [],
        "handler": tool_usage_summary,
    },
    {
        "name": "usage_events",
        "summary": "检索具体调用记录：时间、请求编号、组织、项目、主体、密钥、模型、状态类别或状态码、令牌、耗时、上游尝试次数、半开探测结果、归属类别（密钥归属类型：个人 / 团队成员 / 团队 / 服务账号 / Agent）、归属来源（项目 / 应用 / 工具分别来自密钥默认还是请求声明）、密钥项目（密钥默认归属项目，老库为空）与用量状态；支持日期范围、分页与汇总（总数、5xx、4xx、令牌），与用量事件页同口径。等价于“被拒”的状态类别是 4xx。",
        "properties": {
            "hours": {"type": "integer", "description": "最近多少小时，默认 24，最多 8784（366 天）"},
            "window_hours": {"type": "integer", "description": "兼容旧参数：hours 未给时按这个时间窗（小时）"},
            "from": {"type": "string", "description": "起始时间（含），RFC 3339，如 2026-12-20T00:00:00Z；给了 from/to 优先于小时窗"},
            "to": {"type": "string", "description": "结束时间（不含），RFC 3339，如 2026-12-22T00:00:00Z"},
            "org_id": {"type": "string"},
            "project_id": {"type": "string"},
            "subject_id": {"type": "string"},
            "key_id": {"type": "string"},
            "model": {"type": "string"},
            "status": {"type": "string", "description": "状态：2xx / 4xx / 5xx 类别或具体状态码，如 200 / 429 / 500"},
            "request_id": {"type": "string", "description": "请求编号（1–128 位字母、数字、_ . : -）；事件行含 MCP 计数列 mcp_tool_calls/mcp_rounds"},
            "limit": {"type": "integer", "description": "最多返回几条，默认 50，1–500"},
            "offset": {"type": "integer", "description": "跳过多少条，默认 0"},
        },
        "required": [],
        "handler": tool_usage_events,
    },
    {
        "name": "usage_unpriced",
        "summary": "未计价跟踪：缺价格、缺令牌数、无接入点的调用与未计价占比，可按维度（org / team / project / user / agent / key / model）与原因下钻。",
        "properties": {
            "window_days": {"type": "integer", "description": "最近多少个统计日（含今日），默认 1，最多 366"},
            "window_hours": {"type": "integer", "description": "兼容旧参数：按小时换算成天数（最多 720 小时）"},
            "group_by": {"type": "string", "enum": ["model", "org", "team", "project", "user", "agent", "key"], "description": "下钻维度，默认 model"},
            "reason": {
                "type": "string",
                "enum": ["missing_price", "missing_tokens", "missing_endpoint"],
                "description": "只看某类未计价原因；不给就全列",
            },
            "limit": {"type": "integer", "description": "最多返回几组，默认 20，最多 100"},
        },
        "required": [],
        "handler": tool_usage_unpriced,
    },
    {
        "name": "list_changes",
        "summary": "最近的变更与权限审计记录：分类（配置/密钥/配额/价格/权限/重载）、来源（登记库变更审计 / 账号与权限审计）、影响范围、结果、理由、时间。问「最近改了什么」「谁改了角色」「权限变更」时用。",
        "properties": {
            "limit": {"type": "integer", "description": "最多几条，默认 20，最多 100"},
            "category": {
                "type": "string",
                "enum": ["config", "key", "quota", "price", "permission", "reload"],
                "description": "只看某种分类；不给就按当前角色的审计范围全给",
            },
        },
        "required": [],
        "handler": tool_list_changes,
    },
    {
        "name": "mcp_governance",
        "summary": "MCP 桥接治理：当前允许来源、轮数上限、超时、重试与 MCP 熔断配置，以及按来源保存的凭证元数据（掩码、指纹、更新时间；不含明文与密文）。",
        "properties": {},
        "required": [],
        "handler": tool_mcp_governance,
    },
    {
        "name": "routing_policy",
        "summary": "路由策略只读视图：当前故障转移开关、跨服务商策略、候选顺序、连接/响应头超时、重试与熔断参数、默认值以及候选接入点列表。",
        "properties": {},
        "required": [],
        "handler": tool_routing_policy,
    },
    {
        "name": "list_circuits",
        "summary": "熔断器只读快照：每条线路的状态（closed / open / half_open）、连续失败、打开与冷却时间、最近失败时刻与熔断配置。",
        "properties": {},
        "required": [],
        "handler": tool_list_circuits,
    },
    {
        "name": "list_backups",
        "summary": "数据库备份目录与最近备份清单：目录可读与否、备份名、时间、大小、校验状态与库清单。只读，不读快照内容。",
        "properties": {"limit": {"type": "integer", "description": "最多返回几份备份，默认 10，最多 20"}},
        "required": [],
        "handler": tool_list_backups,
    },
    {
        "name": "usage_timezone_status",
        "summary": "统计时区设置与日汇总实况：当前偏移、标签、已生成的偏移、是否待重载并重算（rebuild_required）、是否正在重建（rebuilding）与重试提示。",
        "properties": {},
        "required": [],
        "handler": tool_usage_timezone_status,
    },
    {
        "name": "usage_health",
        "summary": "用量事件通道健康与容量：队列容量 / 排队 / 丢弃与失败计数、SQLite 写库耗时、用量库大小与最近重建时间。问「有没有丢事件」「通道健康」「用量库多大」时用。",
        "properties": {},
        "required": [],
        "handler": tool_usage_health,
    },
    {
        "name": "list_accounts",
        "summary": "账号清单：登录名、展示名、类型（内部 / 外部）、角色、状态、是否须改密、创建与最近登录时间。不含密码哈希与邀请令牌。",
        "properties": {},
        "required": [],
        "handler": tool_list_accounts,
    },
    {
        "name": "list_permission_matrix",
        "summary": "只读权限矩阵：按当前权限矩阵的角色 × 动作规则（按角色 × 动作列出允许 / 禁止 / 仅绑定范围 / 按令牌授权）。",
        "properties": {},
        "required": [],
        "handler": tool_list_permission_matrix,
    },
    {
        "name": "list_auth_events",
        "summary": "认证与账号审计事件：登录成功/失败、退出、改密、会话撤销、账号与角色变更等；可按事件名或账号过滤。只对完整审计角色开放。",
        "properties": {
            "limit": {"type": "integer", "description": "最多几条，默认 20，最多 100"},
            "event": {"type": "string", "description": "只看某个事件名，例如 role_changed / login_failed"},
            "account_id": {"type": "string", "description": "只看这个账号相关的事件"},
        },
        "required": [],
        "handler": tool_list_auth_events,
    },
    {
        "name": "list_quotas",
        "summary": "网关本地配额与限流策略（组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent）、周期、请求 / 令牌 / 金额上限（微美元整数返回，展示按美元）、速率限制、软硬限与当前用量占比。属于网关本地配额口径，不是上游接入方账户余额或套餐额度。",
        "properties": {},
        "required": [],
        "handler": tool_list_quotas,
    },
    {
        "name": "list_model_groups",
        "summary": "V1.2 模型组属性与对外发布矩阵：展示名、是否发布、可见组织、排序策略与接入点数。",
        "properties": {},
        "required": [],
        "handler": tool_list_model_groups,
    },
    {
        "name": "list_alerts",
        "summary": "V1.2 告警规则与最近告警事件（配额阈值 / 成本异常 / 上游故障 / 凭证到期 / 安全通知 / 入驻任务失败 / 上游跟踪失败）：含阈值/条件摘要、收件人、订阅角色、关联渠道与事件详情摘要；可按规则或类型过滤最近事件。只读，不触发评估与通知发送。",
        "properties": {
            "limit": {"type": "integer", "description": "最近事件条数，默认 20，最多 50"},
            "rule_id": {"type": "string", "description": "只看该规则的事件；不给就全部"},
            "kind": {"type": "string", "description": "只看某类告警事件，如 quota_threshold / upstream_failure"},
        },
        "required": [],
        "handler": tool_list_alerts,
    },
    {
        "name": "probe_endpoint",
        "summary": "测试一个接入点：发一个最小的真实请求，回报可达与否和上游状态码（2xx 才算真能用，401 / 400 多半是凭证或模型名的问题）；不写熔断状态。",
        "properties": {"endpoint_id": {"type": "string", "description": "接入点编号"}},
        "required": ["endpoint_id"],
        "handler": tool_probe_endpoint,
    },
    {
        "name": "provider_model_diff",
        "summary": "对比一个已有接入方的上游模型清单与本地已登记线路：列出可新增的模型、已登记模型、仅本地有的模型；只读，不写库，应用改动仍要先出预览并人工确认。",
        "properties": {"provider_id": {"type": "string", "description": "接入方编号"}},
        "required": ["provider_id"],
        "handler": tool_provider_model_diff,
    },
    {
        "name": "onboarding_mail_settings",
        "summary": "平台入驻系统邮件配置：启用状态、SMTP 主机与端口、加密方式、账号名、发件人、回复与支持邮箱、站点名、访问地址、授权码是否已配置、系统邮件密钥是否可用与更新信息；不含密码与密文。",
        "properties": {},
        "required": [],
        "handler": tool_onboarding_mail_settings,
    },
    {
        "name": "list_onboarding_templates",
        "summary": "平台入驻邮件模板：不给模板键时列出各模板键的主题、版本、更新人与正文字数；指定模板键（account_invite / organization_invite / team_invite）时返回该模板主题与正文。",
        "properties": {
            "template_key": {"type": "string", "description": "可选：指定模板键查主题与正文；不给只列摘要"},
        },
        "required": [],
        "handler": tool_list_onboarding_templates,
    },
    {
        "name": "onboarding_policy",
        "summary": "平台入驻默认开通策略：自助注册开关、允许邮箱域名、默认账号类型与角色、默认组织/团队/项目/模型、更新信息、校验结果与公共邮箱域名提醒。",
        "properties": {},
        "required": [],
        "handler": tool_onboarding_policy,
    },
    {
        "name": "list_onboarding_deliveries",
        "summary": "平台入驻邮件投递记录：投递类型、模板与版本、收件人、关联对象、状态（failed 失败 / pending 待重试等）、尝试次数、下次重试时间、最近错误与时间；可按状态、邮件类型、关联对象过滤。",
        "properties": {
            "status": {"type": "string", "enum": ["pending", "sending", "sent", "failed"], "description": "只看某种投递状态，例如 failed / pending"},
            "mail_type": {"type": "string", "description": "只看某种邮件类型，例如 account_invite / registration_verify / test"},
            "related_kind": {"type": "string", "description": "关联对象类型，例如 invitation"},
            "related_id": {"type": "string", "description": "关联对象编号"},
            "limit": {"type": "integer", "description": "最多返回几条，默认 100，最多 500"},
        },
        "required": [],
        "handler": tool_list_onboarding_deliveries,
    },
    {
        "name": "list_sso_providers",
        "summary": "已启用的单点登录（SSO）提供商：提供商编号、显示名与图标；不返回客户端标识、密钥或授权地址。",
        "properties": {},
        "required": [],
        "handler": tool_list_sso_providers,
    },
    {
        "name": "list_sso_identities",
        "summary": "外部身份绑定：默认查当前账号（与安全设置页一致）；传 account_id 查指定账号（需账号读取权限，与用户详情页一致）；字段为提供商、外部主体、提供商侧邮箱与验证/绑定/最近登录时间。",
        "properties": {
            "account_id": {"type": "string", "description": "可选：查指定账号的绑定（需要 account.read 权限）；不给查当前账号"},
        },
        "required": [],
        "handler": tool_list_sso_identities,
    },
    {
        "name": "list_catalog_models",
        "summary": "对外发布的模型目录：模型标识、显示名、说明、上下文与输出上限、上线状态、对外单价（当前未定义口径，恒为 null 并附说明）；可按模型编号过滤。不含成本价、路由与凭证。",
        "properties": {
            "model_id": {"type": "string", "description": "可选：只看这个模型编号；不给列全部可见模型"},
        },
        "required": [],
        "handler": tool_list_catalog_models,
    },
    {
        "name": "list_denied_requests",
        "summary": "最近被拒请求：时间、请求编号、路径、状态码、原因、脱敏密钥前缀、来源地址、客户端、明细与组织编号；按当前角色范围裁剪（成本管理员只看配额与限流原因），可按状态码、原因与条数过滤。不含请求体与明文密钥。",
        "properties": {
            "status_code": {"type": "integer", "description": "只看某种状态码：401 / 413 / 415 / 429"},
            "reason": {"type": "string", "description": "只看某种拒绝原因，例如 quota_exceeded / rate_limited"},
            "limit": {"type": "integer", "description": "最多返回几条，默认 100，最多 500"},
        },
        "required": [],
        "handler": tool_list_denied_requests,
    },
]

DECLARATIONS = READ_TOOLS


def tool_schemas() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": item["name"],
                "description": item["summary"],
                "parameters": {
                    "type": "object",
                    "properties": item.get("properties") or {},
                    "required": item.get("required") or [],
                },
            },
        }
        for item in DECLARATIONS
    ]


def handlers() -> dict:
    return {item["name"]: item["handler"] for item in DECLARATIONS}


ROLE_AWARE_TOOLS = {"list_changes", "list_auth_events"}
CONTEXT_AWARE_TOOLS = {
    "list_organizations",
    "organization_detail",
    "list_keys",
    "list_teams",
    "team_detail",
    "onboarding_mail_settings",
    "list_onboarding_templates",
    "onboarding_policy",
    "list_onboarding_deliveries",
    "list_sso_providers",
    "list_sso_identities",
    "list_catalog_models",
    "list_denied_requests",
    "usage_events",
}


def dispatch(name: str, args: dict | None = None, role: str | None = None, ctx: dict | None = None) -> dict:
    fn = handlers().get(str(name))
    if fn is None:
        return {"ok": False, "error": "没有这个工具：" + str(name)}
    try:
        if name in CONTEXT_AWARE_TOOLS:
            effective = dict(ctx) if isinstance(ctx, dict) else {}
            if role is not None and not effective.get("role"):
                effective["role"] = role
            return fn(args or {}, effective)
        if name in ROLE_AWARE_TOOLS:
            return fn(args or {}, role)
        return fn(args or {})
    except Exception as exc:  # 工具内部出错不能把通道带崩
        return {"ok": False, "error": "工具执行出错（%s）" % type(exc).__name__}
