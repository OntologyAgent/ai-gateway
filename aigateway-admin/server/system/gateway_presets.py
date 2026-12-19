"""网关接入方模板目录读取（唯一来源：网关 `provider-presets.json`，经 `GET /admin/presets` 暴露）。

管理面不保存模板副本：上游跟踪、订阅 API-Key 验证与开接入都从这里取同一份目录。
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

import httpx


def load_gateway_presets(
    *,
    base_url: str | None = None,
    token: str | None = None,
    timeout: float = 10.0,
    http_client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """从网关管理接口读取接入方模板目录。"""
    base = (base_url or os.environ.get("GATEWAY_BASE_URL") or "http://127.0.0.1:8080").rstrip("/")
    admin_token = token or os.environ.get("GATEWAY_ADMIN_TOKEN") or ""
    if not admin_token:
        raise RuntimeError("gateway_admin_token_not_configured")
    host = (urlparse(base).hostname or "").lower()
    trust_env = not (host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"))
    owned = http_client is None
    client = http_client or httpx.Client(timeout=timeout, trust_env=trust_env)
    try:
        response = client.get(
            base + "/admin/presets",
            headers={"Authorization": "Bearer " + admin_token, "Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise RuntimeError("gateway_unreachable:" + type(exc).__name__) from exc
    finally:
        if owned:
            client.close()
    if response.status_code != 200:
        raise RuntimeError(f"gateway_presets_http_{response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("gateway_presets_invalid_json") from exc
    presets = payload.get("presets") if isinstance(payload, dict) else None
    if not isinstance(presets, list):
        raise RuntimeError("gateway_presets_invalid_shape")
    return [item for item in presets if isinstance(item, dict)]
