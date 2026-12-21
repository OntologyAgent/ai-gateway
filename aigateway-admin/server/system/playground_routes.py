"""Playground 只读预检路由：模型能力元数据与发送前路由/配额预判。

权限只用 `key.read`（不要求 `config.read`）；密钥明文不进管理面，浏览器只送
SHA-256 哈希用于定位虚拟密钥。只读 SQLite 与转发网关 `/admin/route-preview`。
"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.system.catalog_governance import read_quotas

router = APIRouter()

_KEY_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_ENTRY_FORMATS = ("anthropic_messages", "openai_chat", "openai_responses")
_SCOPE_COLUMNS = (
    ("org", "organization_id"),
    ("team", "team_id"),
    ("project", "project_id"),
    ("user", "user_id"),
    ("agent", "agent_id"),
)


def _main():
    from server import main

    return main


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@router.get("/api/playground/models")
async def playground_models(request: Request) -> JSONResponse:
    """Playground 轻量模型能力元数据（只需 key.read，不需要 config.read）。

    按启用中的 chat 接入点聚合每个模型组的协议与思考档位；不返回任何凭证/上游地址。
    """
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.REGISTRY_DB or not Path(main.REGISTRY_DB).exists():
        return JSONResponse({"error": "registry_not_configured"}, status_code=503)

    optional = ("effort_levels", "effort_default", "input_modalities")
    base_sql = """
        SELECT d.model_name, d.native_format, d.model_kind, d.enabled AS endpoint_enabled,
               p.enabled AS provider_enabled, d.context_window, d.max_output_tokens{display}
        FROM endpoints d JOIN providers p ON p.id = d.provider_id
    """
    try:
        conn = sqlite3.connect(f"file:{main.REGISTRY_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            display = main._optional_columns(conn, "endpoints", optional)
            rows = [
                dict(r)
                for r in conn.execute(
                    base_sql.format(display=main._select_columns("d", display))
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "registry_unreadable", "detail": str(exc)}, status_code=503)

    grouped: dict[str, dict] = {}
    for row in rows:
        if not row.get("endpoint_enabled") or not row.get("provider_enabled") or row.get("model_kind") != "chat":
            continue
        main._decode_json_lists(row)
        name = row.get("model_name")
        if not isinstance(name, str) or not name:
            continue
        item = grouped.setdefault(
            name,
            {
                "model_name": name,
                "native_formats": [],
                "effort_levels": None,
                "effort_default": None,
                "context_window": None,
                "max_output_tokens": None,
            },
        )
        fmt = row.get("native_format")
        if isinstance(fmt, str) and fmt and fmt not in item["native_formats"]:
            item["native_formats"].append(fmt)
        levels = row.get("effort_levels")
        if isinstance(levels, list):
            if item["effort_levels"] is None:
                item["effort_levels"] = []
            for level in levels:
                if isinstance(level, str) and level and level not in item["effort_levels"]:
                    item["effort_levels"].append(level)
        default = row.get("effort_default")
        if isinstance(default, str) and default and item["effort_default"] is None:
            item["effort_default"] = default
        for key in ("context_window", "max_output_tokens"):
            if item[key] is None and isinstance(row.get(key), int):
                item[key] = row[key]

    return JSONResponse(
        {
            "sampled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "models": list(grouped.values()),
        }
    )



def _lookup_key(main, key_hash: str) -> dict | None:
    """按 key_hash 找虚拟密钥的归属字段；找不到/库不可读返回 None（不报错）。"""
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return None
    wanted = ("id", "allowed_models") + tuple(column for _, column in _SCOPE_COLUMNS)
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()}
            selected = [column for column in wanted if column in columns]
            if "id" not in selected:
                return None
            row = conn.execute(
                f"SELECT {', '.join(selected)} FROM virtual_keys WHERE key_hash = ? LIMIT 1",
                (key_hash,),
            ).fetchone()
            if row is None:
                return None
            info = {column: row[column] for column in selected}
            # organization_id 缺失时按团队回推
            if not info.get("organization_id") and info.get("team_id"):
                try:
                    team = conn.execute(
                        "SELECT organization_id FROM teams WHERE id = ? LIMIT 1",
                        (info["team_id"],),
                    ).fetchone()
                    if team is not None and team[0]:
                        info["organization_id"] = team[0]
                except sqlite3.Error:
                    pass
            return info
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _matching_quotas(main, key_info: dict | None) -> list[dict]:
    if key_info is None:
        return []
    scopes: set[tuple[str, str]] = {("key", str(key_info["id"]))}
    for kind, column in _SCOPE_COLUMNS:
        value = key_info.get(column)
        if value:
            scopes.add((kind, str(value)))
    if key_info.get("team_id") and key_info.get("user_id"):
        scopes.add(("team_member", f"{key_info['team_id']}:{key_info['user_id']}"))
    out = []
    for policy in read_quotas(main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB):
        if (str(policy.get("scope_kind")), str(policy.get("scope_id"))) not in scopes:
            continue
        out.append(
            {
                "scope_kind": policy.get("scope_kind"),
                "scope_id": policy.get("scope_id"),
                "period": policy.get("period") or "month",
                "max_requests": policy.get("max_requests"),
                "max_tokens": policy.get("max_tokens"),
                "max_amount_micros": policy.get("max_amount_micros"),
                "remaining": policy.get("remaining"),
                "over_by": policy.get("over_by"),
                "used_percent": policy.get("used_percent"),
            }
        )
    return out


@router.post("/api/playground/preflight")
async def playground_preflight(request: Request) -> JSONResponse:
    """发送前预检：按模型预览路由（含密钥可见性/模型白名单）并返回该密钥相关配额余量。

    密钥只以 SHA-256 哈希参与查找；网关预判失败时返回 200 与 route_error，不阻塞发送。
    """
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        return JSONResponse({"error": "invalid_parameters", "detail": "model 必填"}, status_code=422)
    entry_format = body.get("entry_format") or "anthropic_messages"
    if entry_format not in _ENTRY_FORMATS:
        return JSONResponse({"error": "invalid_entry_format"}, status_code=422)
    key_hash = body.get("key_hash")
    if key_hash not in (None, ""):
        if not isinstance(key_hash, str) or not _KEY_HASH_RE.fullmatch(key_hash):
            return JSONResponse({"error": "invalid_key_hash"}, status_code=422)

    key_info = _lookup_key(main, key_hash) if isinstance(key_hash, str) and key_hash else None
    quotas = _matching_quotas(main, key_info)
    route = None
    route_error = None
    if not main.GATEWAY_ADMIN_TOKEN:
        route_error = "admin_token_not_configured"
    else:
        payload: dict = {"model": model.strip(), "entry_format": entry_format}
        if key_info:
            if key_info.get("organization_id"):
                payload["org_id"] = str(key_info["organization_id"])
            allowed = key_info.get("allowed_models")
            if allowed not in (None, ""):
                payload["key_allowed_models"] = str(allowed)
        try:
            async with main._gateway_client(timeout=5.0) as client:
                res = await client.post(
                    f"{main.GATEWAY_BASE_URL}/admin/route-preview",
                    headers={
                        "Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}",
                        "Accept": "application/json",
                    },
                    json=payload,
                )
            try:
                data = res.json()
            except ValueError:
                data = None
            if res.status_code >= 400 or not isinstance(data, dict):
                route_error = "gateway_rejected"
            else:
                route = data
        except httpx.HTTPError:
            route_error = "gateway_unreachable"

    return JSONResponse(
        {
            "sampled_at": _now_iso(),
            "model": model.strip(),
            "entry_format": entry_format,
            "key": {
                "matched": key_info is not None,
                "id": str(key_info["id"]) if key_info else None,
            },
            "route": route,
            "route_error": route_error,
            "quotas": quotas,
        }
    )
