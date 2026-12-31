"""写操作统一确认层测试辅助（#235）：通过真实预览接口获取一次性确认令牌。"""

from __future__ import annotations

import httpx


def require_confirm_token(response: httpx.Response, kind: str, target: str) -> str:
    if response.status_code != 200:
        raise AssertionError(
            f"确认预览失败 {kind}/{target}: {response.status_code} {response.text}"
        )
    body = response.json()
    confirm = body.get("confirm") or {}
    if not confirm.get("confirmable"):
        raise AssertionError(f"确认预览不可确认 {kind}/{target}: {body}")
    token = body.get("confirm_token")
    if not isinstance(token, str) or not token:
        raise AssertionError(f"确认预览未签发令牌 {kind}/{target}: {body}")
    return token


async def preview_token(
    client: httpx.AsyncClient,
    kind: str,
    target: str,
    params: dict | None = None,
) -> str:
    payload: dict = {"kind": kind, "target": target}
    if params is not None:
        payload["params"] = params
    response = await client.post("/api/confirm/preview", json=payload)
    return require_confirm_token(response, kind, target)


async def confirm_headers(
    client: httpx.AsyncClient,
    kind: str,
    target: str,
    params: dict | None = None,
) -> dict[str, str]:
    return {"X-Confirm-Token": await preview_token(client, kind, target, params)}
