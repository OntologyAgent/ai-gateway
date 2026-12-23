"""订阅模板对应的接入配置与 API-Key 可用性验证（M5.15 扩展）。

职责：
- 按订阅模板的 preset_id 从网关 provider-presets.json（经 `GET /admin/presets`）读取接入方模板，
  取协议面、默认地址、模型列表接口、品牌展示与推荐模型；
- 用提供的 API-Key 调一次上游模型列表接口，判断 Key 是否可用，并返回命中模板的模型；
- 只做读取与校验，不落库、不记录、不回显明文 Key。

边界：接入预设以网关 provider-presets.json 为唯一来源，本模块不保存副本；
新增订阅厂商时先在网关模板目录发布对应 preset_id，再在订阅模板目录引用。
"""

from __future__ import annotations

import httpx

from server.subscriptions import service as subscription_service
from server.system.gateway_presets import load_gateway_presets

MAX_KEY_CHARS = 512
MIN_KEY_CHARS = 8
MAX_AVAILABLE_MODELS = 50
_ACCESS_FIELDS = (
    "preset_id",
    "provider_name",
    "protocols",
    "base_urls",
    "icon_key",
    "brand_color",
    "website",
    "api_key_url",
    "default_models",
)


class SubscriptionAccessError(Exception):
    def __init__(self, code: str, status: int = 422, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail or code


def _load_presets() -> list[dict]:
    try:
        return load_gateway_presets()
    except RuntimeError as exc:
        raise SubscriptionAccessError(
            "gateway_presets_unavailable", 503, "读不到网关接入方模板目录（%s）" % exc
        ) from exc


def access_for_preset(preset_id: str, presets: list[dict] | None = None) -> dict | None:
    """从网关接入方模板目录取一条 preset，映射为订阅接入配置；目录里没有返回 None。"""
    wanted = str(preset_id or "").strip()
    if not wanted:
        return None
    items = presets if presets is not None else _load_presets()
    preset = next((item for item in items if isinstance(item, dict) and item.get("preset_id") == wanted), None)
    if preset is None:
        return None
    protocols = [item for item in (preset.get("protocols") or []) if isinstance(item, str)]
    base_urls_raw = preset.get("base_urls") if isinstance(preset.get("base_urls"), dict) else {}
    base_urls = {str(key): value for key, value in base_urls_raw.items() if isinstance(value, str)}
    models_raw = preset.get("default_models") if isinstance(preset.get("default_models"), list) else []
    return {
        "preset_id": str(preset.get("preset_id") or ""),
        "provider_name": str(preset.get("name") or preset.get("preset_id") or ""),
        "protocols": protocols,
        "base_urls": base_urls,
        "models_url": str(preset.get("models_url") or ""),
        "models_auth": str(preset.get("models_auth") or ""),
        "icon_key": str(preset.get("icon_key") or ""),
        "brand_color": str(preset.get("brand_color") or ""),
        "website": str(preset.get("website") or ""),
        "api_key_url": str(preset.get("api_key_url") or ""),
        "default_models": [dict(item) for item in models_raw if isinstance(item, dict)],
    }


def _template_and_access(template_id: str, presets: list[dict] | None = None) -> tuple[dict, dict]:
    wanted = str(template_id or "").strip()
    try:
        templates = subscription_service.list_templates().get("templates") or []
    except subscription_service.SubscriptionError as exc:
        raise SubscriptionAccessError("subscription_templates_not_ready", 503, exc.detail) from exc
    template = next((item for item in templates if item.get("template_id") == wanted), None)
    if template is None:
        raise SubscriptionAccessError("subscription_template_not_found", 404, "找不到订阅模板：" + wanted)
    access = access_for_preset(str(template.get("preset_id") or ""), presets)
    if access is None:
        raise SubscriptionAccessError(
            "access_preset_missing",
            422,
            "网关接入方模板目录里没有这个订阅模板的预设："
            + str(template.get("preset_id") or "")
            + "（检查网关 provider-presets.json）",
        )
    if not access["models_url"].startswith("https://"):
        raise SubscriptionAccessError("models_url_missing", 422, "这个订阅模板的网关预设缺少模型列表地址")
    if not access["models_auth"]:
        raise SubscriptionAccessError("models_auth_missing", 422, "这个订阅模板的网关预设缺少模型列表鉴权方式")
    if not access["protocols"]:
        raise SubscriptionAccessError(
            "access_preset_invalid", 503, "网关预设 " + access["preset_id"] + " 没有可用协议面"
        )
    for protocol in access["protocols"]:
        if not str(access["base_urls"].get(protocol) or "").startswith("https://"):
            raise SubscriptionAccessError(
                "access_preset_invalid",
                503,
                "网关预设 " + access["preset_id"] + " 缺少 " + protocol + " 的 https 地址",
            )
    return template, access


def validate_api_key_shape(api_key: object) -> str:
    """只校验形状，不访问网络、不回显内容。"""
    if not isinstance(api_key, str):
        raise SubscriptionAccessError("invalid_api_key", 422, "API-Key 必须是文本")
    value = api_key.strip()
    if not value:
        raise SubscriptionAccessError("api_key_required", 422, "API-Key 必填")
    if len(value) < MIN_KEY_CHARS:
        raise SubscriptionAccessError("invalid_api_key", 422, "API-Key 至少 8 个字符")
    if len(value) > MAX_KEY_CHARS:
        raise SubscriptionAccessError("invalid_api_key", 422, "API-Key 太长（最多 512 个字符）")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise SubscriptionAccessError("invalid_api_key", 422, "API-Key 不能包含空白或控制字符（多半是复制时带了换行）")
    return value


def match_template_models(
    template_models: list[str],
    available_models: list[str],
    default_models: list[dict],
) -> list[str]:
    """把上游 /models 返回的模型 ID 映射回订阅模板的客户端模型名。

    上游返回的可能是客户端别名（如 kimi-k3.1-pro），也可能是上游真实 ID（如 k3.1-pro）；
    网关预设的 default_models 记录了 client -> upstream 的映射，两种写法都要认。
    """
    available = {str(name).strip().lower() for name in available_models if isinstance(name, str) and name.strip()}
    aliases: dict[str, set[str]] = {}
    for item in default_models if isinstance(default_models, list) else []:
        if not isinstance(item, dict):
            continue
        client = str(item.get("client") or "").strip()
        upstream = str(item.get("upstream") or "").strip()
        if not client:
            continue
        target = aliases.setdefault(client.lower(), {client.lower()})
        if upstream:
            target.add(upstream.lower())
    matched: list[str] = []
    for name in template_models:
        candidate = str(name or "").strip()
        if not candidate:
            continue
        names = aliases.get(candidate.lower(), {candidate.lower()})
        if any(alias in available for alias in names):
            matched.append(candidate)
    return matched


def parse_models_payload(payload: object) -> list[str]:
    items = payload.get("data") if isinstance(payload, dict) else None
    models: list[str] = []
    if isinstance(items, list):
        for item in items:
            ident: object = None
            if isinstance(item, dict):
                ident = item.get("id") or item.get("model") or item.get("name")
            elif isinstance(item, str):
                ident = item
            if isinstance(ident, str) and ident and ident not in models:
                models.append(ident)
    return models


async def _fetch_models(access: dict, api_key: str) -> httpx.Response:
    headers = {"Accept": "application/json"}
    auth = access.get("models_auth") or "bearer"
    if auth == "anthropic":
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
    else:
        headers["Authorization"] = "Bearer " + api_key
    url = str(access.get("models_url") or "")
    if not url.startswith("https://"):
        raise SubscriptionAccessError("models_url_missing", 422, "这个订阅模板的接入配置缺少模型列表地址")
    async with httpx.AsyncClient(timeout=20.0) as client:
        return await client.get(url, headers=headers)


async def verify_key(template_id: str, api_key: object, *, presets: list[dict] | None = None) -> dict:
    # 先校验输入形状，避免空 Key / 坏形状还去拉网关模板目录或发上游请求
    key = validate_api_key_shape(api_key)
    template, access = _template_and_access(template_id, presets)
    try:
        response = await _fetch_models(access, key)
    except SubscriptionAccessError:
        raise
    except httpx.HTTPError as exc:
        raise SubscriptionAccessError("models_unreachable", 502, "模型列表接口连不上（%s）" % type(exc).__name__) from exc
    if response.status_code in (401, 403):
        raise SubscriptionAccessError(
            "key_rejected", 422, "API-Key 被上游拒绝（HTTP %d）" % response.status_code
        )
    if response.status_code != 200:
        raise SubscriptionAccessError(
            "models_http_error", 502, "模型列表接口返回 HTTP %d" % response.status_code
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise SubscriptionAccessError("models_invalid_json", 502, "模型列表接口返回的不是 JSON") from exc
    models = parse_models_payload(payload)
    template_models = [str(item) for item in template.get("models") or []]
    matched = match_template_models(template_models, models, access.get("default_models") or [])
    return {
        "ok": True,
        "template_id": str(template["template_id"]),
        "preset_id": str(template["preset_id"]),
        "provider_name": template.get("provider_name") or access["provider_name"],
        "model_count": len(models),
        "matched_models": matched,
        "available_models": models[:MAX_AVAILABLE_MODELS],
        "access": {field: access[field] for field in _ACCESS_FIELDS},
    }
