"""M2.5 已有接入方同步上游模型清单：拉取上游列表并和本地线路做差异（只读，不写库）。

上游请求由网关代发：管理面不持有、不解密接入方密钥；网关按模板的 models_url 与接入方
自己的凭证拉列表，返回模板与模型清单。这里只负责读登记库做对比、生成待确认的
endpoint.upsert 候选；是否应用仍走现有 /api/change/plan + apply 链路。
"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

PROVIDER_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")

SHORT_PROTOCOL = {
    "anthropic_messages": "anthropic",
    "openai_chat": "chat",
    "openai_responses": "responses",
}

ERROR_TEXT = {
    "invalid_provider_id": "接入方编号只能用 1-64 位小写字母、数字、- 和 _",
    "registry_not_configured": "管理面没有接登记库",
    "registry_unreadable": "登记库读不了",
    "provider_not_found": "没有这个接入方",
    "models_url_missing": "这个接入方的模板没有模型列表接口",
    "credential_unavailable": "凭证不可用：确认密钥已入库，且网关总钥匙配置正确",
    "models_unreachable": "模型列表接口连不上",
    "models_invalid_json": "模型列表接口返回的不是 JSON",
    "gateway_unreachable": "网关不可达",
    "admin_token_not_configured": "管理面没配置网关令牌",
    "gateway_invalid_json": "网关返回格式不对",
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _slug(text: str) -> str:
    return re.sub(r"[^-a-z0-9]+", "-", str(text).lower()).strip("-")


def _meta_for(preset: dict, model_id: str) -> dict | None:
    for item in preset.get("default_models") or []:
        if not isinstance(item, dict):
            continue
        if item.get("client") == model_id or item.get("upstream") == model_id:
            return item
    return None


def _normalize_remote(remote_models: list) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for item in remote_models if isinstance(remote_models, list) else []:
        if not isinstance(item, dict):
            continue
        ident = item.get("id")
        if not isinstance(ident, str) or not ident or ident in seen:
            continue
        seen.add(ident)
        name = item.get("name")
        out.append({"id": ident, "name": name if isinstance(name, str) else ""})
    return out


def build_diff(provider: dict, preset: dict, endpoints: list[dict], remote_models: list) -> dict:
    """把上游返回的模型清单和登记库里的线路对比，生成新增候选与仅本地有的提示。"""
    provider_id = str(provider.get("id") or "")
    remote = _normalize_remote(remote_models)
    remote_ids = {item["id"] for item in remote}
    all_endpoints = [item for item in endpoints if isinstance(item, dict)]
    own = [item for item in all_endpoints if item.get("provider_id") == provider_id]
    existing_ids = {str(item.get("id") or "") for item in all_endpoints if item.get("id")}

    def matches(endpoint: dict, remote_id: str) -> bool:
        return endpoint.get("upstream_model") == remote_id or endpoint.get("model_name") == remote_id

    existing_models: list[dict] = []
    new_remote: list[dict] = []
    for item in remote:
        hits = sorted(str(ep.get("id") or "") for ep in own if matches(ep, item["id"]))
        if hits:
            existing_models.append({"id": item["id"], "name": item["name"], "endpoint_ids": hits})
        else:
            new_remote.append(item)

    local_only_groups: dict[tuple[str, str], list[str]] = {}
    for endpoint in sorted(own, key=lambda item: (str(item.get("model_name") or ""), str(item.get("id") or ""))):
        model_name = str(endpoint.get("model_name") or "")
        upstream_model = str(endpoint.get("upstream_model") or "")
        if upstream_model in remote_ids or model_name in remote_ids:
            continue
        key = (model_name, upstream_model)
        local_only_groups.setdefault(key, []).append(str(endpoint.get("id") or ""))
    local_only = [
        {"model_name": model_name, "upstream_model": upstream_model, "endpoint_ids": sorted(ids)}
        for (model_name, upstream_model), ids in sorted(local_only_groups.items())
    ]

    protocols = [item for item in (preset.get("protocols") or []) if isinstance(item, str)]
    base_urls = preset.get("base_urls") if isinstance(preset.get("base_urls"), dict) else {}
    planned_ids: set[str] = set()
    line_index = 0
    new_models: list[dict] = []
    for item in new_remote:
        meta = _meta_for(preset, item["id"])
        client = str((meta or {}).get("client") or item["id"])
        upstream = str((meta or {}).get("upstream") or item["id"])
        lines: list[dict] = []
        for protocol in protocols:
            base = str(base_urls.get(protocol) or "").strip()
            short = SHORT_PROTOCOL.get(protocol, "line")
            endpoint_id = (provider_id + "-" + _slug(client) + "-" + short)[:64]
            conflict_reason: str | None = None
            if not base or base == "https://":
                conflict_reason = "base_url_missing"
            elif endpoint_id in existing_ids or endpoint_id in planned_ids:
                conflict_reason = "endpoint_id_exists"
            planned_ids.add(endpoint_id)
            line: dict = {
                "endpoint_id": endpoint_id,
                "native_format": protocol,
                "base_url": base,
                "conflict": conflict_reason is not None,
                "conflict_reason": conflict_reason,
            }
            if conflict_reason is None:
                op: dict = {
                    "op": "endpoint.upsert",
                    "id": endpoint_id,
                    "provider_id": provider_id,
                    "model_name": client,
                    "native_format": protocol,
                    "upstream_model": upstream,
                    "base_url": base,
                    "model_kind": "chat",
                    "priority": 100 - line_index,
                    "enabled": True,
                }
                if meta:
                    if meta.get("context_window"):
                        op["context_window"] = meta["context_window"]
                    if meta.get("max_output_tokens"):
                        op["max_output_tokens"] = meta["max_output_tokens"]
                    if meta.get("input_modalities"):
                        op["input_modalities"] = list(meta["input_modalities"])
                    if meta.get("effort_levels"):
                        op["effort_levels"] = list(meta["effort_levels"])
                    if meta.get("effort_default"):
                        op["effort_default"] = meta["effort_default"]
                line["op"] = op
                line_index += 1
            lines.append(line)
        new_models.append(
            {
                "id": item["id"],
                "name": item["name"],
                "client": client,
                "upstream": upstream,
                "selectable": bool(lines) and not any(line["conflict"] for line in lines),
                "lines": lines,
            }
        )

    return {
        "provider_id": provider_id,
        "preset_id": preset.get("preset_id") or provider.get("type"),
        "preset_name": preset.get("name") or "",
        "protocols": protocols,
        "remote_count": len(remote),
        "existing_count": len(existing_models),
        "new_count": len(new_models),
        "local_only_count": len(local_only),
        "remote_models": remote,
        "existing_models": existing_models,
        "new_models": new_models,
        "local_only_models": local_only,
    }


def _load_context(registry_db: str | None, provider_id: str) -> tuple[tuple[dict, list[dict]] | None, tuple[int, str] | None]:
    if not registry_db or not Path(registry_db).exists():
        return None, (503, "registry_not_configured")
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(providers)").fetchall()}
            type_column = '"type"' if "type" in columns else "NULL"
            row = conn.execute(
                f"SELECT id, name, enabled, credential_ref, {type_column} AS type FROM providers WHERE id = ?",
                (provider_id,),
            ).fetchone()
            if row is None:
                return None, (404, "provider_not_found")
            provider = dict(row)
            endpoints = [
                dict(item)
                for item in conn.execute(
                    "SELECT id, provider_id, model_name, native_format, upstream_model, base_url, priority, enabled"
                    " FROM endpoints ORDER BY id"
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error:
        return None, (503, "registry_unreadable")
    return (provider, endpoints), None


def _gateway_call(
    provider_id: str,
    *,
    gateway_base_url: str,
    admin_token: str,
    timeout: float,
    client: httpx.Client | None = None,
) -> tuple[dict, int | None]:
    """调用网关的模型列表接口；返回 (响应体, None) 或 (错误体, HTTP 状态码)。"""
    if not admin_token:
        return {"error": "admin_token_not_configured"}, 503
    base = (gateway_base_url or "").rstrip("/")
    host = (urlparse(base).hostname or "").lower()
    trust_env = not (host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"))
    owned = client is None
    http = client or httpx.Client(timeout=timeout, trust_env=trust_env)
    try:
        response = http.post(
            base + "/admin/providers/" + provider_id + "/models",
            headers={"Authorization": "Bearer " + admin_token, "Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        return {"error": "gateway_unreachable", "detail": type(exc).__name__}, 502
    finally:
        if owned:
            http.close()
    if response.status_code == 401:
        return {"error": "gateway_auth_failed"}, 503
    try:
        body = response.json()
    except ValueError:
        return {"error": "gateway_invalid_json", "status": response.status_code}, 502
    if not isinstance(body, dict):
        return {"error": "gateway_invalid_json"}, 502
    if response.status_code >= 400:
        error = body.get("error")
        result: dict = {"error": error if isinstance(error, str) and error else "gateway_http_error"}
        if error == "models_http_error" and isinstance(body.get("status"), int):
            result["status"] = body["status"]
        elif error not in ERROR_TEXT:
            result["gateway_status"] = response.status_code
        return result, response.status_code
    return body, None


def detect_for_provider(
    provider_id: str,
    *,
    registry_db: str | None,
    gateway_base_url: str,
    admin_token: str,
    timeout: float = 25.0,
    client: httpx.Client | None = None,
) -> tuple[int, dict]:
    """检测已有接入方与上游模型的差异；结果 200，错误带稳定错误码。"""
    if not PROVIDER_ID_RE.fullmatch(provider_id or ""):
        return 422, {"ok": False, "error": "invalid_provider_id"}
    loaded, err = _load_context(registry_db, provider_id)
    if err is not None:
        return err[0], {"ok": False, "error": err[1]}
    assert loaded is not None
    provider, endpoints = loaded
    if not provider.get("type"):
        return 422, {"ok": False, "error": "models_url_missing"}
    body, status = _gateway_call(
        provider_id,
        gateway_base_url=gateway_base_url,
        admin_token=admin_token,
        timeout=timeout,
        client=client,
    )
    if status is not None:
        payload = {"ok": False}
        payload.update(body)
        if payload.get("error") == "gateway_http_error":
            payload["gateway_status"] = payload.get("gateway_status") or status
        return status, payload
    preset = body.get("preset")
    remote = body.get("models")
    if not isinstance(preset, dict) or not isinstance(remote, list):
        return 502, {"ok": False, "error": "gateway_invalid_json"}
    if body.get("provider_id") != provider_id:
        return 502, {"ok": False, "error": "gateway_invalid_json"}
    diff = build_diff(provider, preset, endpoints, remote)
    diff["ok"] = True
    diff["sampled_at"] = body.get("sampled_at") or _now()
    return 200, diff
