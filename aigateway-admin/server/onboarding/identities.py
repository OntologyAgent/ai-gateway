"""外部身份绑定底座（V1.5）：提供商适配协议、结果模型、注册表与绑定仓储封装。

范围边界（C-007 / FR-020–FR-026）：

- 本模块只交付后续 V1.6 适配器共用的稳定协议、进程内注册表与绑定/解绑封装，
  不注册任何真实提供商，不暴露 SSO 登录、回调或绑定管理路由，不宣称单点登录已上线。
- 真实钉钉、飞书、Microsoft Entra 以及其他 OIDC/SAML 适配器在 V1.6 任务中实现，
  通过 ``IdentityProviderAdapter`` 协议接入，不修改账号、组织、团队或默认开通模型。
- V1.6 后续仍需补齐：真实适配器实现、state/nonce 短期会话存储、绑定管理路由、
  首次登录复用邀请/白名单/默认开通流程、防锁死解绑路由与审计事件
  （``identity_bind``/``identity_unbind``/``sso_login_success`` 等）。
- ``build_default_registry()`` 返回空注册表；真实适配器由 V1.6 在应用启动时注册。
  本模块只保存进程内适配器引用，不写数据库、不记录日志、不保存提供商令牌或原始响应。

防锁死约定：账号必须始终保留至少一种可登录方式。本地密码按 ``AuthStore`` 语义只在
账号 ``status == 'active'`` 且存在 ``password_hash`` 时可用；账号停用时其外部身份不可登录。
因此非 active 账号的可登录方式总数为 0，解绑会被拒绝（``409 last_login_method``）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from server.auth.store import AuthError, normalize_email
from server.onboarding.store import OnboardingStore, _clean_identity_part, utc_iso

PROVIDER_ID_MAX_LENGTH = 256
ERROR_CODE_MAX_LENGTH = 128
PROVIDER_ERROR_FALLBACK = "provider_error"
PUBLIC_DISPLAY_NAME_MAX_LENGTH = 128
PUBLIC_ICON_MAX_LENGTH = 512


def _normalize_error_code(code: Any) -> str:
    if not isinstance(code, str):
        return PROVIDER_ERROR_FALLBACK
    stripped = code.strip()
    if (
        not stripped
        or len(stripped) > ERROR_CODE_MAX_LENGTH
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped)
    ):
        return PROVIDER_ERROR_FALLBACK
    return stripped


def normalize_provider_email(value: Any) -> str | None:
    """规范化提供商返回的邮箱；缺失或格式不合法返回 None，不抛错。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return normalize_email(value)
    except AuthError:
        return None


class ProviderError(Exception):
    """提供商适配器稳定错误；只保存稳定错误码与可重试标记，不携带令牌或原始响应。"""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        self.code = _normalize_error_code(code)
        self.retryable = bool(retryable)
        super().__init__(self.code)

    def __repr__(self) -> str:
        return f"ProviderError(code={self.code!r}, retryable={self.retryable!r})"


@dataclass(frozen=True)
class ProviderIdentity:
    """提供商回调返回的稳定身份；subject 是唯一认证主体，邮箱只用于首次匹配。"""

    provider: str
    subject: str
    email: str | None
    email_verified: bool
    display_name: str = ""
    issuer: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError("provider is required")
        if not isinstance(self.subject, str) or not self.subject.strip():
            raise ValueError("subject is required")
        provider = self.provider.strip()
        subject = self.subject.strip()
        display_name = self.display_name.strip() if isinstance(self.display_name, str) else ""
        if isinstance(self.issuer, str):
            issuer = self.issuer.strip() or None
        elif self.issuer is None:
            issuer = None
        else:
            raise ValueError("issuer must be a string or None")
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "subject", subject)
        object.__setattr__(self, "display_name", display_name)
        object.__setattr__(self, "issuer", issuer)
        object.__setattr__(self, "email", normalize_provider_email(self.email))
        object.__setattr__(self, "email_verified", bool(self.email_verified))


def eligible_email(identity: ProviderIdentity) -> str | None:
    """返回可用于白名单/邀请匹配的邮箱；缺失、非法或未验证一律 None，不回退 subject。"""
    if not identity.email_verified:
        return None
    return normalize_provider_email(identity.email)


def can_auto_provision(identity: ProviderIdentity) -> bool:
    """只有提供商返回已验证有效邮箱时才满足自助开通/白名单匹配的邮箱前置条件。"""
    return eligible_email(identity) is not None


@runtime_checkable
class IdentityProviderAdapter(Protocol):
    """V1.6 真实提供商适配器必须实现的协议；state/nonce/PKCE 由调用方生成并短期保存。"""

    provider_id: str

    def authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str | None = None,
        code_challenge: str | None = None,
    ) -> str: ...

    async def exchange_callback(
        self,
        *,
        code: str,
        redirect_uri: str,
        expected_state: str,
        expected_nonce: str | None = None,
        code_verifier: str | None = None,
    ) -> ProviderIdentity: ...


@dataclass(frozen=True)
class ProviderPublicInfo:
    """注册表对外公开的提供商元数据，不含任何配置或凭据。"""

    provider_id: str
    display_name: str
    icon: str | None = None


def _validate_provider_id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or value != value.strip()
        or not value
        or len(value) > PROVIDER_ID_MAX_LENGTH
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ProviderError("invalid_provider_id")
    return value


class IdentityProviderRegistry:
    """进程内提供商注册表；按 provider_id 精确匹配（区分大小写），线程安全。"""

    def __init__(self) -> None:
        self._adapters: dict[str, IdentityProviderAdapter] = {}
        self._lock = threading.RLock()

    def register(self, adapter: IdentityProviderAdapter) -> None:
        provider_id = _validate_provider_id(getattr(adapter, "provider_id", None))
        with self._lock:
            if provider_id in self._adapters:
                raise ProviderError("provider_already_registered")
            self._adapters[provider_id] = adapter

    def get(self, provider_id: str) -> IdentityProviderAdapter | None:
        if not isinstance(provider_id, str):
            return None
        with self._lock:
            return self._adapters.get(provider_id)

    def public_providers(self) -> list[ProviderPublicInfo]:
        with self._lock:
            items = sorted(self._adapters.items(), key=lambda item: item[0])
        public: list[ProviderPublicInfo] = []
        for provider_id, adapter in items:
            display_name = getattr(adapter, "display_name", None)
            if not isinstance(display_name, str) or not display_name.strip():
                display_name = provider_id
            else:
                display_name = display_name.strip()[:PUBLIC_DISPLAY_NAME_MAX_LENGTH]
            icon = getattr(adapter, "icon", None)
            if not isinstance(icon, str) or not icon.strip():
                icon = None
            else:
                icon = icon.strip()[:PUBLIC_ICON_MAX_LENGTH]
            public.append(
                ProviderPublicInfo(provider_id=provider_id, display_name=display_name, icon=icon)
            )
        return public


def build_default_registry() -> IdentityProviderRegistry:
    """V1.5 默认空注册表；不导入或注册任何真实提供商，每次调用返回独立实例。"""
    return IdentityProviderRegistry()


class IdentityBindingService:
    """基于 ``OnboardingStore`` 的外部身份绑定封装：唯一约束映射与防锁死不变量。"""

    def __init__(self, store: OnboardingStore) -> None:
        self.store = store

    # ── 绑定 CRUD ─────────────────────────────────────────
    def bind(
        self,
        provider: str,
        subject: str,
        account_id: str,
        *,
        email_at_provider: str | None = None,
        verified_at: str | None = None,
    ) -> dict[str, Any]:
        """绑定外部身份；唯一约束冲突映射为稳定错误码。"""
        try:
            return self.store.create_account_identity(
                provider,
                subject,
                account_id,
                email_at_provider=email_at_provider,
                verified_at=verified_at,
            )
        except AuthError as exc:
            if exc.code == "identity_conflict":
                raise AuthError("identity_already_bound", 409, "外部身份已绑定其他账号。") from exc
            if exc.code == "identity_provider_conflict":
                raise AuthError("identity_account_conflict", 409, "账号已绑定该提供商。") from exc
            raise

    def bind_identity(self, identity: ProviderIdentity, account_id: str) -> dict[str, Any]:
        """按提供商结果模型绑定；只有已验证有效邮箱才写入 verified_at。"""
        if not isinstance(identity, ProviderIdentity):
            raise AuthError("invalid_identity", 400, "外部身份参数无效。")
        verified_at = utc_iso(self.store.now()) if can_auto_provision(identity) else None
        return self.bind(
            identity.provider,
            identity.subject,
            account_id,
            email_at_provider=identity.email,
            verified_at=verified_at,
        )

    def get(self, provider: str, subject: str) -> dict[str, Any] | None:
        return self.store.get_account_identity(provider, subject)

    def list_for_account(self, account_id: str) -> list[dict[str, Any]]:
        return self.store.list_account_identities(account_id)

    # ── 防锁死 helper ─────────────────────────────────────
    def remaining_login_methods(
        self,
        account_id: str,
        *,
        exclude: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """统计账号仍可用的登录方式；停用/非 active 账号不计任何可用方式。"""
        if not isinstance(account_id, str) or not account_id:
            raise AuthError("account_not_found", 404, "账号不存在。")
        exclude_provider: str | None = None
        exclude_subject: str | None = None
        if exclude is not None:
            exclude_provider = _clean_identity_part(exclude[0])
            exclude_subject = _clean_identity_part(exclude[1])
        with self.store._ro() as conn:
            account = conn.execute(
                "SELECT status, password_hash FROM admin_accounts WHERE id=?",
                (account_id,),
            ).fetchone()
            if account is None:
                raise AuthError("account_not_found", 404, "账号不存在。")
            if exclude_provider is None or exclude_subject is None:
                count_row = conn.execute(
                    "SELECT COUNT(*) FROM admin_account_identities WHERE account_id=?",
                    (account_id,),
                ).fetchone()
            else:
                count_row = conn.execute(
                    "SELECT COUNT(*) FROM admin_account_identities "
                    "WHERE account_id=? AND NOT (provider=? AND external_subject=?)",
                    (account_id, exclude_provider, exclude_subject),
                ).fetchone()
        status = account["status"]
        active = status == "active"
        remaining_identities = int(count_row[0]) if count_row is not None else 0
        password_usable = active and bool(account["password_hash"])
        identities_usable = remaining_identities if active else 0
        return {
            "account_id": account_id,
            "account_status": status,
            "password_usable": password_usable,
            "external_identities_usable": identities_usable,
            "total": int(password_usable) + identities_usable,
        }

    def can_unbind(self, provider: str, subject: str) -> bool:
        """查询式预检：解绑后账号是否仍保留至少一种可登录方式。"""
        provider_key = _clean_identity_part(provider)
        subject_key = _clean_identity_part(subject)
        binding = self.store.get_account_identity(provider_key, subject_key)
        if binding is None:
            raise AuthError("identity_not_found", 404, "外部身份绑定不存在。")
        methods = self.remaining_login_methods(
            binding["account_id"], exclude=(provider_key, subject_key),
        )
        return methods["total"] > 0

    def unbind(self, provider: str, subject: str) -> bool:
        """原子校验并解绑；最后一个登录方式返回 409 last_login_method 且不删除绑定。"""
        provider_key = _clean_identity_part(provider)
        subject_key = _clean_identity_part(subject)
        with self.store._tx() as conn:
            binding = conn.execute(
                "SELECT account_id FROM admin_account_identities "
                "WHERE provider=? AND external_subject=?",
                (provider_key, subject_key),
            ).fetchone()
            if binding is None:
                raise AuthError("identity_not_found", 404, "外部身份绑定不存在。")
            account_id = binding["account_id"]
            account = conn.execute(
                "SELECT status, password_hash FROM admin_accounts WHERE id=?",
                (account_id,),
            ).fetchone()
            if account is None:
                raise AuthError("account_not_found", 404, "账号不存在。")
            remaining_row = conn.execute(
                "SELECT COUNT(*) FROM admin_account_identities "
                "WHERE account_id=? AND NOT (provider=? AND external_subject=?)",
                (account_id, provider_key, subject_key),
            ).fetchone()
            active = account["status"] == "active"
            password_usable = active and bool(account["password_hash"])
            remaining_identities = int(remaining_row[0]) if remaining_row is not None else 0
            identities_usable = remaining_identities if active else 0
            if int(password_usable) + identities_usable == 0:
                raise AuthError("last_login_method", 409, "账号必须保留至少一种登录方式。")
            deleted = conn.execute(
                "DELETE FROM admin_account_identities WHERE provider=? AND external_subject=?",
                (provider_key, subject_key),
            )
            if deleted.rowcount != 1:
                raise AuthError("identity_not_found", 404, "外部身份绑定不存在。")
            return True
