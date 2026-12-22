"""V1.6 企业 SSO 提供商适配器与环境配置。

内置钉钉、飞书、Microsoft Entra，以及通用 OIDC 配置；SAML 等后续提供商通过
IdentityProviderAdapter 注册到同一 IdentityProviderRegistry，不修改账号与成员模型。
所有凭据只从环境变量读取；HTTP 调用支持注入 httpx transport，测试不访问外部网络。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

import httpx

from server.onboarding.identities import (
    IdentityProviderAdapter,
    IdentityProviderRegistry,
    ProviderError,
    ProviderIdentity,
    normalize_provider_email,
)
from server.onboarding.oidc import verify_id_token

PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
DEFAULT_TIMEOUT_SECONDS = 10.0

DINGTALK_AUTHORIZE_URL = "https://login.dingtalk.com/oauth2/auth"
DINGTALK_TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/userAccessToken"
DINGTALK_USERINFO_URL = "https://api.dingtalk.com/v1.0/contact/users/me"

FEISHU_AUTHORIZE_URL = "https://open.feishu.cn/open-apis/authen/v1/authorize"
FEISHU_TOKEN_URL = "https://accounts.feishu.cn/oauth/v3/token"
FEISHU_USERINFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"

ENTRA_AUTHORIZE_BASE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
ENTRA_TOKEN_BASE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
ENTRA_JWKS_BASE = "https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys"
ENTRA_ISSUER_BASE = "https://login.microsoftonline.com/{tenant}/v2.0"


def _env(env: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        value = env.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _append_query(url: str, params: Mapping[str, Any]) -> str:
    parts = urlsplit(url)
    existing = parse_qsl(parts.query, keep_blank_values=True)
    added = [(key, str(value)) for key, value in params.items() if value is not None]
    query = urlencode([*existing, *added])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _bool_claim(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes"):
        return True
    return False


def _response_error_code(response: httpx.Response, default: str = "provider_http_error") -> ProviderError:
    if response.status_code == 429 or response.status_code >= 500:
        return ProviderError("provider_unavailable", retryable=True)
    if response.status_code in (400, 401, 403):
        return ProviderError(default)
    return ProviderError(default)


class _HttpAdapter:
    """适配器共用 HTTP 调用；错误只映射稳定码，不携带响应体或请求内容。"""

    provider_id: str
    display_name: str
    icon: str | None = None

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.transport = transport
        self.timeout = timeout

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        data: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        auth: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=self.timeout, follow_redirects=False,
            ) as client:
                response = await client.request(
                    method, url, headers=dict(headers or {}), data=data, json=json_body, auth=auth,
                )
        except httpx.TimeoutException as exc:
            raise ProviderError("provider_timeout", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("provider_unreachable", retryable=True) from exc
        if response.status_code >= 400:
            raise _response_error_code(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("provider_invalid_response") from exc
        if not isinstance(payload, dict):
            raise ProviderError("provider_invalid_response")
        return payload


class DingTalkAdapter(_HttpAdapter):
    provider_id = "dingtalk"
    display_name = "钉钉"
    icon = "dingtalk"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        authorize_url: str | None = None,
        token_url: str | None = None,
        userinfo_url: str | None = None,
        scope: str = "openid",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(transport=transport)
        if not client_id or not client_secret:
            raise ProviderError("provider_config_invalid")
        self.client_id = client_id
        self.client_secret = client_secret
        self.authorize_url = authorize_url or DINGTALK_AUTHORIZE_URL
        self.token_url = token_url or DINGTALK_TOKEN_URL
        self.userinfo_url = userinfo_url or DINGTALK_USERINFO_URL
        self.scope = scope or "openid"

    def authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        if not state or not redirect_uri:
            raise ProviderError("provider_config_invalid")
        params: dict[str, Any] = {
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "client_id": self.client_id,
            "scope": self.scope,
            "state": state,
            "prompt": "consent",
        }
        return _append_query(self.authorize_url, params)

    async def exchange_callback(
        self,
        *,
        code: str,
        redirect_uri: str,
        expected_state: str,
        expected_nonce: str | None = None,
        code_verifier: str | None = None,
    ) -> ProviderIdentity:
        if not isinstance(code, str) or not code.strip() or not redirect_uri:
            raise ProviderError("provider_callback_invalid")
        if not isinstance(expected_state, str) or not expected_state:
            raise ProviderError("provider_callback_invalid")
        token_payload = await self._request_json(
            "POST",
            self.token_url,
            json_body={
                "clientId": self.client_id,
                "clientSecret": self.client_secret,
                "code": code,
                "grantType": "authorization_code",
            },
        )
        access_token = token_payload.get("accessToken") or token_payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ProviderError("provider_token_failed")
        user = await self._request_json(
            "GET", self.userinfo_url, headers={"x-acs-dingtalk-access-token": access_token},
        )
        subject = user.get("unionId") or user.get("openId")
        if not isinstance(subject, str) or not subject.strip():
            raise ProviderError("provider_subject_missing")
        email = user.get("email") or user.get("orgEmail") or user.get("emailAddress")
        normalized_email = normalize_provider_email(email)
        display_name = user.get("nick") if isinstance(user.get("nick"), str) else ""
        return ProviderIdentity(
            provider=self.provider_id,
            subject=subject.strip(),
            email=normalized_email,
            email_verified=bool(normalized_email),
            display_name=display_name.strip(),
            issuer="dingtalk",
        )


class FeishuAdapter(_HttpAdapter):
    provider_id = "feishu"
    display_name = "飞书"
    icon = "feishu"

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        authorize_url: str | None = None,
        token_url: str | None = None,
        userinfo_url: str | None = None,
        scope: str = "contact:user.base:readonly contact:user.email:readonly",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(transport=transport)
        if not app_id or not app_secret:
            raise ProviderError("provider_config_invalid")
        self.app_id = app_id
        self.app_secret = app_secret
        self.authorize_url = authorize_url or FEISHU_AUTHORIZE_URL
        self.token_url = token_url or FEISHU_TOKEN_URL
        self.userinfo_url = userinfo_url or FEISHU_USERINFO_URL
        self.scope = scope

    def authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        if not state or not redirect_uri:
            raise ProviderError("provider_config_invalid")
        return _append_query(self.authorize_url, {
            "app_id": self.app_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": self.scope,
            "state": state,
        })

    async def exchange_callback(
        self,
        *,
        code: str,
        redirect_uri: str,
        expected_state: str,
        expected_nonce: str | None = None,
        code_verifier: str | None = None,
    ) -> ProviderIdentity:
        if not isinstance(code, str) or not code.strip() or not redirect_uri:
            raise ProviderError("provider_callback_invalid")
        if not isinstance(expected_state, str) or not expected_state:
            raise ProviderError("provider_callback_invalid")
        token_payload = await self._request_json(
            "POST",
            self.token_url,
            data={
                "grant_type": "authorization_code",
                "client_id": self.app_id,
                "client_secret": self.app_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
        )
        data = token_payload.get("data") if isinstance(token_payload.get("data"), dict) else token_payload
        access_token = data.get("access_token") or token_payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ProviderError("provider_token_failed")
        user_payload = await self._request_json(
            "GET", self.userinfo_url, headers={"Authorization": f"Bearer {access_token}"},
        )
        user = user_payload.get("data") if isinstance(user_payload.get("data"), dict) else user_payload
        subject = user.get("union_id") or user.get("open_id") or user.get("user_id")
        if not isinstance(subject, str) or not subject.strip():
            raise ProviderError("provider_subject_missing")
        if user.get("is_tenant") is False:
            email = None
        else:
            email = user.get("enterprise_email") or user.get("email")
        normalized_email = normalize_provider_email(email)
        display_name = user.get("name") or user.get("en_name") or ""
        if not isinstance(display_name, str):
            display_name = ""
        return ProviderIdentity(
            provider=self.provider_id,
            subject=subject.strip(),
            email=normalized_email,
            email_verified=bool(normalized_email),
            display_name=display_name.strip(),
            issuer="feishu",
        )


class GenericOidcAdapter(_HttpAdapter):
    """通用 OIDC 授权码 + PKCE 适配器；要求 ID Token 验签，不接受 alg=none。"""

    def __init__(
        self,
        *,
        provider_id: str,
        display_name: str,
        issuer: str,
        authorization_endpoint: str,
        token_endpoint: str,
        jwks_uri: str,
        client_id: str,
        client_secret: str,
        scopes: tuple[str, ...] = ("openid", "profile", "email"),
        email_claim: str = "email",
        email_verified_claim: str = "email_verified",
        icon: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(transport=transport)
        values = {
            "provider_id": provider_id, "display_name": display_name, "issuer": issuer,
            "authorization_endpoint": authorization_endpoint, "token_endpoint": token_endpoint,
            "jwks_uri": jwks_uri, "client_id": client_id, "client_secret": client_secret,
        }
        if any(not isinstance(value, str) or not value.strip() for value in values.values()):
            raise ProviderError("provider_config_invalid")
        if not PROVIDER_ID_RE.fullmatch(provider_id):
            raise ProviderError("provider_config_invalid")
        self.provider_id = provider_id
        self.display_name = display_name.strip()
        self.icon = icon
        self.issuer = issuer.strip()
        self.authorization_endpoint = authorization_endpoint.strip()
        self.token_endpoint = token_endpoint.strip()
        self.jwks_uri = jwks_uri.strip()
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.scopes = tuple(scope for scope in scopes if isinstance(scope, str) and scope.strip())
        self.email_claim = email_claim or "email"
        self.email_verified_claim = email_verified_claim or "email_verified"

    def authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        if not state or not redirect_uri:
            raise ProviderError("provider_config_invalid")
        params: dict[str, Any] = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes) or "openid",
            "state": state,
        }
        if nonce:
            params["nonce"] = nonce
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        return _append_query(self.authorization_endpoint, params)

    async def exchange_callback(
        self,
        *,
        code: str,
        redirect_uri: str,
        expected_state: str,
        expected_nonce: str | None = None,
        code_verifier: str | None = None,
    ) -> ProviderIdentity:
        if not isinstance(code, str) or not code.strip() or not redirect_uri:
            raise ProviderError("provider_callback_invalid")
        if not isinstance(expected_state, str) or not expected_state:
            raise ProviderError("provider_callback_invalid")
        token_payload = await self._request_json(
            "POST",
            self.token_endpoint,
            data={
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                **({"code_verifier": code_verifier} if code_verifier else {}),
            },
        )
        id_token = token_payload.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise ProviderError("provider_id_token_missing")
        jwks = await self._request_json("GET", self.jwks_uri)
        claims = verify_id_token(
            id_token,
            jwks,
            issuer=self.issuer,
            audience=self.client_id,
            expected_nonce=expected_nonce,
        )
        email = normalize_provider_email(claims.get(self.email_claim))
        verified = _bool_claim(claims.get(self.email_verified_claim))
        display_name = claims.get("name") if isinstance(claims.get("name"), str) else ""
        return ProviderIdentity(
            provider=self.provider_id,
            subject=str(claims["sub"]),
            email=email,
            email_verified=verified and email is not None,
            display_name=display_name.strip(),
            issuer=self.issuer,
        )


class EntraOidcAdapter(GenericOidcAdapter):
    def __init__(
        self,
        *,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        authorize_url: str | None = None,
        token_url: str | None = None,
        jwks_uri: str | None = None,
        issuer: str | None = None,
        client_id_override: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not tenant_id or not client_id or not client_secret:
            raise ProviderError("provider_config_invalid")
        tenant = tenant_id.strip()
        super().__init__(
            provider_id="entra",
            display_name="Microsoft Entra",
            issuer=issuer or ENTRA_ISSUER_BASE.format(tenant=tenant),
            authorization_endpoint=authorize_url or ENTRA_AUTHORIZE_BASE.format(tenant=tenant),
            token_endpoint=token_url or ENTRA_TOKEN_BASE.format(tenant=tenant),
            jwks_uri=jwks_uri or ENTRA_JWKS_BASE.format(tenant=tenant),
            client_id=client_id_override or client_id,
            client_secret=client_secret,
            scopes=("openid", "profile", "email"),
            transport=transport,
        )
        self.tenant_id = tenant
        self.icon = "entra"


def parse_oidc_configs(raw: str | None) -> tuple[list[dict[str, Any]], list[str]]:
    """解析 SSO_OIDC_PROVIDERS；错误只返回稳定字段名，不回显 secret。"""
    if raw is None or not raw.strip():
        return [], []
    try:
        payload = json.loads(raw)
    except ValueError:
        return [], ["SSO_OIDC_PROVIDERS 不是合法 JSON"]
    if not isinstance(payload, list):
        return [], ["SSO_OIDC_PROVIDERS 必须是 JSON 数组"]
    configs: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(payload):
        if not isinstance(item, Mapping):
            errors.append(f"第 {index + 1} 项必须是对象")
            continue
        provider_id = item.get("provider_id")
        if not isinstance(provider_id, str) or not PROVIDER_ID_RE.fullmatch(provider_id):
            errors.append(f"第 {index + 1} 项 provider_id 无效")
            continue
        if provider_id in seen or provider_id in ("dingtalk", "feishu", "entra"):
            errors.append(f"provider_id 重复或保留：{provider_id}")
            continue
        required = (
            "display_name", "issuer", "authorization_endpoint", "token_endpoint",
            "jwks_uri", "client_id", "client_secret",
        )
        if any(not isinstance(item.get(key), str) or not item.get(key, "").strip() for key in required):
            errors.append(f"provider_id={provider_id} 缺少必填配置")
            continue
        scopes_raw = item.get("scopes", ["openid", "profile", "email"])
        if isinstance(scopes_raw, str):
            scopes = [part for part in scopes_raw.split() if part]
        elif isinstance(scopes_raw, list) and all(isinstance(part, str) for part in scopes_raw):
            scopes = [part.strip() for part in scopes_raw if part.strip()]
        else:
            errors.append(f"provider_id={provider_id} scopes 无效")
            continue
        if not scopes:
            scopes = ["openid", "profile", "email"]
        configs.append({
            "provider_id": provider_id,
            "display_name": item["display_name"].strip(),
            "issuer": item["issuer"].strip(),
            "authorization_endpoint": item["authorization_endpoint"].strip(),
            "token_endpoint": item["token_endpoint"].strip(),
            "jwks_uri": item["jwks_uri"].strip(),
            "client_id": item["client_id"].strip(),
            "client_secret": item["client_secret"].strip(),
            "scopes": tuple(scopes),
            "email_claim": str(item.get("email_claim") or "email"),
            "email_verified_claim": str(item.get("email_verified_claim") or "email_verified"),
            "icon": item.get("icon") if isinstance(item.get("icon"), str) else None,
        })
        seen.add(provider_id)
    return configs, errors


def build_registry_from_env(
    env: Mapping[str, str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> IdentityProviderRegistry:
    """按环境变量构建启用提供商注册表；缺失/无效配置不注册（失败关闭）。"""
    environ = env if env is not None else __import__("os").environ
    registry = IdentityProviderRegistry()
    dt_id = _env(environ, "SSO_DINGTALK_CLIENT_ID", "DINGTALK_APP_KEY")
    dt_secret = _env(environ, "SSO_DINGTALK_CLIENT_SECRET", "DINGTALK_APP_SECRET")
    if dt_id and dt_secret:
        try:
            registry.register(DingTalkAdapter(
                client_id=dt_id, client_secret=dt_secret,
                authorize_url=_env(environ, "SSO_DINGTALK_AUTHORIZE_URL"),
                token_url=_env(environ, "SSO_DINGTALK_TOKEN_URL"),
                userinfo_url=_env(environ, "SSO_DINGTALK_USERINFO_URL"),
                scope=_env(environ, "SSO_DINGTALK_SCOPE") or "openid",
                transport=transport,
            ))
        except ProviderError:
            pass
    fs_id = _env(environ, "SSO_FEISHU_APP_ID", "FEISHU_APP_ID")
    fs_secret = _env(environ, "SSO_FEISHU_APP_SECRET", "FEISHU_APP_SECRET")
    if fs_id and fs_secret:
        try:
            registry.register(FeishuAdapter(
                app_id=fs_id, app_secret=fs_secret,
                authorize_url=_env(environ, "SSO_FEISHU_AUTHORIZE_URL"),
                token_url=_env(environ, "SSO_FEISHU_TOKEN_URL"),
                userinfo_url=_env(environ, "SSO_FEISHU_USERINFO_URL"),
                scope=_env(environ, "SSO_FEISHU_SCOPE") or "contact:user.base:readonly contact:user.email:readonly",
                transport=transport,
            ))
        except ProviderError:
            pass
    tenant = _env(environ, "SSO_ENTRA_TENANT_ID")
    ent_id = _env(environ, "SSO_ENTRA_CLIENT_ID")
    ent_secret = _env(environ, "SSO_ENTRA_CLIENT_SECRET")
    if tenant and ent_id and ent_secret:
        try:
            registry.register(EntraOidcAdapter(
                tenant_id=tenant, client_id=ent_id, client_secret=ent_secret,
                authorize_url=_env(environ, "SSO_ENTRA_AUTHORIZE_URL"),
                token_url=_env(environ, "SSO_ENTRA_TOKEN_URL"),
                jwks_uri=_env(environ, "SSO_ENTRA_JWKS_URI"),
                issuer=_env(environ, "SSO_ENTRA_ISSUER"),
                transport=transport,
            ))
        except ProviderError:
            pass
    configs, _errors = parse_oidc_configs(environ.get("SSO_OIDC_PROVIDERS"))
    for config in configs:
        try:
            registry.register(GenericOidcAdapter(
                transport=transport,
                provider_id=config["provider_id"],
                display_name=config["display_name"],
                issuer=config["issuer"],
                authorization_endpoint=config["authorization_endpoint"],
                token_endpoint=config["token_endpoint"],
                jwks_uri=config["jwks_uri"],
                client_id=config["client_id"],
                client_secret=config["client_secret"],
                scopes=config["scopes"],
                email_claim=config["email_claim"],
                email_verified_claim=config["email_verified_claim"],
                icon=config["icon"],
            ))
        except ProviderError:
            continue
    return registry
