"""系统邮件 SMTP 授权码加密：环境变量派生的 Fernet 密钥。

- 只从 `ADMIN_MAIL_SECRET_KEY` 读取主密钥，缺失/过短失败关闭，不自动生成、不落库、不写日志。
- HKDF-SHA256 使用固定 salt/info 派生 32 字节对称密钥；每次加密使用随机 IV，同一明文密文不同。
- 异常只暴露稳定错误码，不携带密钥、明文或密文内容。
"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping
from typing import Any

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SECRET_ENV_VAR = "ADMIN_MAIL_SECRET_KEY"
MIN_SECRET_KEY_LENGTH = 32
_HKDF_SALT = b"aigateway-admin-mail-secret-v1"
_HKDF_INFO = b"aigateway-admin-smtp-password-fernet"

MAIL_SECRET_KEY_UNAVAILABLE = "mail_secret_key_unavailable"
MAIL_SECRET_INVALID = "mail_secret_invalid"
MAIL_SECRET_UNREADABLE = "mail_secret_unreadable"

_MESSAGES = {
    MAIL_SECRET_KEY_UNAVAILABLE: "系统邮件密钥未配置，无法加密或发送授权码。",
    MAIL_SECRET_INVALID: "系统邮件密钥或明文无效。",
    MAIL_SECRET_UNREADABLE: "系统邮件密文无法解密。",
}


class MailSecretError(Exception):
    """稳定错误码的邮件密钥异常；消息始终不含敏感值。"""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.message = message or _MESSAGES.get(code, "系统邮件密钥错误。")
        super().__init__(f"{self.code}: {self.message}")


def _env_value(env: Mapping[str, Any] | None) -> str:
    source: Mapping[str, Any] = os.environ if env is None else env
    value = source.get(SECRET_ENV_VAR)
    if not isinstance(value, str):
        return ""
    return value.strip()


def _derive_key(env: Mapping[str, Any] | None) -> bytes:
    raw = _env_value(env)
    if not raw:
        raise MailSecretError(MAIL_SECRET_KEY_UNAVAILABLE)
    if len(raw) < MIN_SECRET_KEY_LENGTH:
        raise MailSecretError(MAIL_SECRET_INVALID)
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    )
    derived = hkdf.derive(raw.encode("utf-8"))
    return base64.urlsafe_b64encode(derived)


def secret_key_available(env: Mapping[str, Any] | None = None) -> bool:
    try:
        _derive_key(env)
    except MailSecretError:
        return False
    return True


def encrypt_secret(plaintext: Any, env: Mapping[str, Any] | None = None) -> str:
    if not isinstance(plaintext, str) or not plaintext or not plaintext.strip():
        raise MailSecretError(MAIL_SECRET_INVALID, "明文不能为空。")
    key = _derive_key(env)
    try:
        token = Fernet(key).encrypt(plaintext.encode("utf-8"))
    except Exception:  # noqa: BLE001 - 不暴露底层细节
        raise MailSecretError(MAIL_SECRET_INVALID)
    return token.decode("ascii")


def decrypt_secret(ciphertext: Any, env: Mapping[str, Any] | None = None) -> str:
    key = _derive_key(env)
    if not isinstance(ciphertext, str) or not ciphertext.strip():
        raise MailSecretError(MAIL_SECRET_UNREADABLE)
    try:
        plain = Fernet(key).decrypt(ciphertext.strip().encode("ascii"))
        return plain.decode("utf-8")
    except Exception:  # noqa: BLE001 - 不暴露底层密文细节
        raise MailSecretError(MAIL_SECRET_UNREADABLE)
