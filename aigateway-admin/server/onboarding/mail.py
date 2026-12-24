"""系统邮件 SMTP 发送、异步投递 worker、重试租约与内置模板渲染。

- 请求线程只入队；SMTP 发送在 worker 中完成，单次 10 秒超时。
- 投递表不保存渲染后的主题/正文/令牌；待发送内容只保存在进程内队列，
  进程重启后无内容可发的投递按稳定错误码失败关闭。
- 所有 SMTP/密钥错误都映射为稳定错误码，日志与响应不出现原始报错、密码或令牌。
"""

from __future__ import annotations

import html as html_lib
import logging
import os
import re
import smtplib
import socket
import ssl
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Protocol

from server.auth.store import AuthError, normalize_email
from server.onboarding import templates
from server.onboarding.crypto import (
    MailSecretError,
    decrypt_secret,
    secret_key_available,
)
from server.onboarding.store import MAIL_TYPES, SECURITY_MODES, TEMPLATE_KEYS, OnboardingStore

logger = logging.getLogger("aigateway.admin.mail")

SMTP_TIMEOUT_SECONDS = 10.0
MAX_DELIVERY_ATTEMPTS = 5
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
LEASE_SECONDS = 60
POLL_INTERVAL_SECONDS = 5.0
_MAX_PENDING_PAYLOADS = 1000

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_MAIL_DEFAULTS: dict[str, str] = {
    "site_name": "AI Gateway",
}


@dataclass
class RenderedMail:
    delivery_id: str
    mail_type: str
    recipient_email: str
    from_address: str
    from_name: str
    reply_to: str | None
    subject: str
    text_body: str
    html_body: str


class MailSender(Protocol):
    def send(self, message: RenderedMail) -> None:  # pragma: no cover - 协议声明
        ...


class MailDeliveryError(Exception):
    """单次投递失败；`code` 为稳定脱敏错误码。"""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        self.message = message or _DELIVERY_MESSAGES.get(code, "邮件发送失败。")
        super().__init__(self.code)


class MailServiceError(Exception):
    """入队/配置阶段错误；`code` 为稳定脱敏错误码。"""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        self.message = message or _DELIVERY_MESSAGES.get(code, "系统邮件不可用。")
        super().__init__(self.code)


_DELIVERY_MESSAGES = {
    "mail_not_configured": "系统邮件服务未启用或配置不完整。",
    "mail_secret_key_unavailable": "系统邮件密钥未配置，无法处理授权码。",
    "mail_secret_invalid": "系统邮件密钥无效。",
    "mail_secret_unreadable": "系统邮件凭据无法解密。",
    "invalid_recipient": "收件人邮箱格式无效。",
    "invalid_mail_type": "邮件类型无效。",
    "mail_template_invalid": "邮件模板无效或渲染失败。",
    "mail_content_unavailable": "投递内容不可用，请重新入队。",
    "smtp_auth_failed": "SMTP 认证失败。",
    "smtp_connect_failed": "无法连接 SMTP 服务器。",
    "smtp_tls_failed": "SMTP 加密握手失败。",
    "smtp_timeout": "SMTP 发送超时。",
    "smtp_send_failed": "SMTP 发送失败。",
}


# ─── 进程内待发送内容（不落库、不写日志）────────────────────────────


_PAYLOAD_LOCK = threading.Lock()
_PAYLOADS: OrderedDict[str, RenderedMail] = OrderedDict()


def _register_payload(message: RenderedMail) -> None:
    with _PAYLOAD_LOCK:
        _PAYLOADS[message.delivery_id] = message
        _PAYLOADS.move_to_end(message.delivery_id)
        while len(_PAYLOADS) > _MAX_PENDING_PAYLOADS:
            _PAYLOADS.popitem(last=False)


def get_pending_payload(delivery_id: str) -> RenderedMail | None:
    with _PAYLOAD_LOCK:
        return _PAYLOADS.get(delivery_id)


def _drop_payload(delivery_id: str) -> None:
    with _PAYLOAD_LOCK:
        _PAYLOADS.pop(delivery_id, None)


def clear_payloads() -> None:
    """测试专用 seam：清空进程内待发送队列以模拟进程重启；生产代码不调用。"""
    with _PAYLOAD_LOCK:
        _PAYLOADS.clear()


# ─── SMTP 传输 ────────────────────────────────────────────────────


def classify_smtp_exception(exc: BaseException) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "smtp_auth_failed"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "invalid_recipient"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "smtp_timeout"
    if isinstance(exc, (ssl.SSLError, smtplib.SMTPNotSupportedError)):
        return "smtp_tls_failed"
    if isinstance(
        exc,
        (
            smtplib.SMTPConnectError,
            smtplib.SMTPServerDisconnected,
            ConnectionError,
            OSError,
            socket.gaierror,
        ),
    ):
        return "smtp_connect_failed"
    return "smtp_send_failed"


def build_email_message(message: RenderedMail) -> EmailMessage:
    for label, value in (
        ("recipient", message.recipient_email),
        ("from", message.from_address),
        ("reply_to", message.reply_to or ""),
        ("subject", message.subject),
    ):
        if not isinstance(value, str):
            raise MailDeliveryError("mail_template_invalid")
        if label == "subject":
            if not value.strip() or "\r" in value or "\n" in value:
                raise MailDeliveryError("mail_template_invalid")
        elif CONTROL_RE.search(value):
            raise MailDeliveryError("mail_template_invalid")
    if not EMAIL_RE.match(message.recipient_email) or not EMAIL_RE.match(message.from_address):
        raise MailDeliveryError("invalid_recipient")
    if message.reply_to and not EMAIL_RE.match(message.reply_to):
        raise MailDeliveryError("mail_template_invalid")
    if not isinstance(message.from_name, str) or CONTROL_RE.search(message.from_name):
        raise MailDeliveryError("mail_template_invalid")
    try:
        msg = EmailMessage()
        msg["Subject"] = message.subject
        msg["From"] = formataddr((message.from_name, message.from_address)) if message.from_name else message.from_address
        msg["To"] = message.recipient_email
        if message.reply_to:
            msg["Reply-To"] = message.reply_to
        msg.set_content(message.text_body)
        msg.add_alternative(message.html_body, subtype="html")
    except (ValueError, TypeError) as exc:
        raise MailDeliveryError("mail_template_invalid") from exc
    return msg


class SmtpMailSender:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        security: str,
        username: str | None,
        password: str | None,
        from_address: str,
        from_name: str,
        reply_to: str | None,
        timeout: float = SMTP_TIMEOUT_SECONDS,
    ):
        self.host = host
        self.port = int(port)
        self.security = security
        self.username = username or None
        self.password = password or None
        self.from_address = from_address
        self.from_name = from_name or ""
        self.reply_to = reply_to or None
        self.timeout = float(timeout)

    def _connect(self):
        context = ssl.create_default_context()
        try:
            if self.security == "ssl":
                return smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
            smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            if self.security == "starttls":
                try:
                    smtp.starttls(context=context)
                except (ssl.SSLError, smtplib.SMTPNotSupportedError) as exc:
                    try:
                        smtp.close()
                    except Exception:  # noqa: BLE001
                        pass
                    raise MailDeliveryError("smtp_tls_failed") from exc
            return smtp
        except MailDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001 - 脱敏映射
            raise MailDeliveryError(classify_smtp_exception(exc)) from exc

    def send(self, message: RenderedMail) -> None:
        try:
            msg = build_email_message(message)
            with self._connect() as smtp:
                if self.username:
                    smtp.login(self.username, self.password or "")
                smtp.send_message(msg)
        except MailDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001 - 脱敏映射，不记录原始报错
            raise MailDeliveryError(classify_smtp_exception(exc)) from exc


# ─── 配置校验与发送器构造 ─────────────────────────────────────────


def _truthy(value: Any) -> bool:
    return bool(value)


def validate_mail_settings(
    data: Mapping[str, Any], existing: Mapping[str, Any] | None, *, has_password: bool,
) -> dict[str, str]:
    """校验邮件配置字段；返回 `{field: message}`，空字典表示通过。"""
    problems: dict[str, str] = {}
    if not isinstance(data, Mapping):
        return {"enabled": "配置无效。"}

    def merged(key: str) -> Any:
        if key in data:
            return data.get(key)
        if existing is not None:
            return existing.get(key)
        return None

    if "enabled" in data:
        value = data["enabled"]
        if not (isinstance(value, bool) or (isinstance(value, int) and value in (0, 1))):
            problems["enabled"] = "启用开关无效。"

    host = merged("host")
    if "host" in data or _truthy(merged("enabled")):
        host_str = host.strip() if isinstance(host, str) else ""
        if not isinstance(host, str) or not host_str or len(host_str) > 255 or CONTROL_RE.search(host) or any(ch.isspace() for ch in host_str):
            problems["host"] = "SMTP 主机无效。"

    port = merged("port")
    if "port" in data or _truthy(merged("enabled")):
        if isinstance(port, bool):
            problems["port"] = "端口无效。"
        else:
            try:
                port_int = int(port)
            except (TypeError, ValueError):
                port_int = 0
            if port_int < 1 or port_int > 65535:
                problems["port"] = "端口必须在 1–65535 之间。"

    security = merged("security")
    if "security" in data or _truthy(merged("enabled")):
        if security not in SECURITY_MODES:
            problems["security"] = "加密方式无效。"

    from_address = merged("from_address")
    if "from_address" in data or _truthy(merged("enabled")):
        if not isinstance(from_address, str) or not EMAIL_RE.match(from_address.strip()):
            problems["from_address"] = "发件地址无效。"

    for field in ("reply_to", "support_email"):
        if field in data:
            value = data[field]
            if value not in (None, ""):
                if not isinstance(value, str) or not EMAIL_RE.match(value.strip()):
                    problems[field] = "邮箱地址无效。"

    if "username" in data and data["username"] is not None and not isinstance(data["username"], str):
        problems["username"] = "账号格式无效。"

    if "site_name" in data:
        value = data["site_name"]
        if value is not None and (not isinstance(value, str) or len(value) > 100):
            problems["site_name"] = "站点名称无效。"

    if "from_name" in data or _truthy(merged("enabled")):
        from_name = merged("from_name")
        if from_name is not None:
            if not isinstance(from_name, str) or len(from_name) > 100 or CONTROL_RE.search(from_name):
                problems["from_name"] = "发件人名称无效。"

    public_base_url = merged("public_base_url")
    if "public_base_url" in data or _truthy(merged("enabled")):
        try:
            templates.validate_public_base_url(public_base_url)
        except templates.TemplateError:
            problems["public_base_url"] = "访问地址必须是合法的 http/https 绝对地址。"

    if _truthy(merged("enabled")):
        username = merged("username")
        if isinstance(username, str) and username.strip() and not has_password:
            problems["password"] = "配置了 SMTP 账号时必须设置授权码。"

    return problems


def validate_settings_complete(settings: Mapping[str, Any]) -> dict[str, str]:
    return validate_mail_settings(dict(settings), None, has_password=bool(settings.get("password_ciphertext")))


def sender_from_settings(settings: Mapping[str, Any], *, env: Mapping[str, Any] | None = None) -> SmtpMailSender:
    problems = validate_settings_complete(settings)
    if problems:
        raise MailServiceError("mail_not_configured")
    if not secret_key_available(env):
        raise MailSecretError("mail_secret_key_unavailable")
    password: str | None = None
    ciphertext = settings.get("password_ciphertext")
    if isinstance(ciphertext, str) and ciphertext:
        password = decrypt_secret(ciphertext, env=env)
    username = settings.get("username")
    if isinstance(username, str) and username.strip() and not password:
        raise MailServiceError("mail_not_configured")
    return SmtpMailSender(
        host=str(settings.get("host") or "").strip(),
        port=int(settings.get("port") or 0),
        security=str(settings.get("security") or ""),
        username=username if isinstance(username, str) and username.strip() else None,
        password=password,
        from_address=str(settings.get("from_address") or "").strip(),
        from_name=str(settings.get("from_name") or ""),
        reply_to=str(settings.get("reply_to") or "").strip() or None,
        timeout=SMTP_TIMEOUT_SECONDS,
    )


def _store_settings(store: Any) -> dict[str, Any] | None:
    getter = getattr(store, "get_mail_settings_internal", None)
    if getter is None:
        return None
    try:
        settings = getter()
    except Exception:  # noqa: BLE001
        return None
    return settings if isinstance(settings, dict) else None


def system_mail_ready(store: Any, *, env: Mapping[str, Any] | None = None) -> bool:
    settings = _store_settings(store)
    if not settings or not bool(settings.get("enabled")):
        return False
    if validate_settings_complete(settings):
        return False
    if not secret_key_available(env):
        return False
    ciphertext = settings.get("password_ciphertext")
    if isinstance(ciphertext, str) and ciphertext:
        try:
            decrypt_secret(ciphertext, env=env)
        except MailSecretError:
            return False
    return True


def onboarding_store_for(raw_store: Any, admin_db: str | None = None) -> Any | None:
    if raw_store is not None and hasattr(raw_store, "get_mail_settings_internal"):
        return raw_store
    db_path = getattr(raw_store, "path", None) or admin_db
    if not db_path:
        return None
    try:
        return OnboardingStore(db_path)
    except Exception:  # noqa: BLE001
        return None


# ─── 渲染 ─────────────────────────────────────────────────────────


def _one_line(value: Any, *, limit: int = 200) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"[\r\n]+", " ", text)
    return text[:limit]


def _html_lines(lines: list[str]) -> str:
    parts = []
    for line in lines:
        safe = html_lib.escape(line)
        if safe:
            parts.append(f"<p>{safe}</p>")
        else:
            parts.append("<br/>")
    return "<div>" + "".join(parts) + "</div>"


def _default_context(settings: Mapping[str, Any], context: Mapping[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = {
        "site_name": str(settings.get("site_name") or "AI Gateway"),
        "support_contact": str(settings.get("support_email") or ""),
        "support_email": str(settings.get("support_email") or ""),
        # 契约：系统发出时邀请人可为空字符串；非组织/团队邀请对应名称为空字符串。
        "inviter_name": "",
        "organization_name": "",
        "team_name": "",
    }
    if isinstance(context, Mapping):
        merged.update(context)
    return merged


def _render_builtin(
    mail_type: str, settings: Mapping[str, Any], context: Mapping[str, Any],
) -> tuple[str, str, str]:
    site = _one_line(context.get("site_name") or settings.get("site_name") or "AI Gateway", limit=80)
    base_url = settings.get("public_base_url")
    if mail_type == "test":
        subject = _one_line(f"[{site}] 系统邮件测试", limit=200)
        text = (
            f"这是一封来自 {site} 的系统邮件测试。\n"
            "收到此邮件表示当前 SMTP 配置可用。\n"
            "如果不是你本人操作，请忽略此邮件。\n"
        )
        return subject, _html_lines([f"这是一封来自 {site} 的系统邮件测试。", "收到此邮件表示当前 SMTP 配置可用。", "如果不是你本人操作，请忽略此邮件。"]), text
    if mail_type in ("password_reset", "registration_verify"):
        token = context.get("token")
        if not isinstance(token, str) or not token:
            raise templates.TemplateError("missing_invitation_token", "token")
        if mail_type == "password_reset":
            path = "/reset-password"
            subject = _one_line(f"[{site}] 重置密码链接", limit=200)
            intro = "我们收到了重置密码的请求。请打开以下链接设置新密码："
            expires = context.get("expires_minutes")
            expiry_line = f"链接有效期：{expires} 分钟。" if expires is not None else "链接有效期较短，请尽快使用。"
            footer = "如果不是你本人请求，请忽略本邮件；链接只能使用一次。"
        elif context.get("purpose") == "sso_email_verify":
            path = "/sso/email"
            subject = _one_line(f"[{site}] 验证邮箱以继续单点登录", limit=200)
            intro = "你正在通过企业单点登录登录管理面。请打开以下链接验证邮箱并继续："
            expires = context.get("expires_minutes")
            expiry_line = f"链接有效期：{expires} 分钟。" if expires is not None else "链接有效期较短，请尽快使用。"
            footer = "如果不是你本人操作，请忽略本邮件；链接只能使用一次。"
        else:
            path = "/register/verify"
            subject = _one_line(f"[{site}] 验证你的邮箱", limit=200)
            intro = "请打开以下链接验证你的邮箱并完成注册："
            expires = context.get("expires_minutes")
            expiry_line = f"链接有效期：{expires} 分钟。" if expires is not None else "链接有效期较短，请尽快使用。"
            footer = "如果不是你本人请求，请忽略本邮件；链接只能使用一次。"
        link = templates.build_invitation_link(base_url, token, path=path)
        login = context.get("login_name")
        greeting = f"你好，{_one_line(login, limit=120)}：" if login else "你好："
        lines = [greeting, intro, link, expiry_line, footer]
        text = "\n".join(lines) + "\n"
        html = (
            f"<div><p>{html_lib.escape(greeting)}</p>"
            f"<p>{html_lib.escape(intro)}</p>"
            f"<p><a href=\"{html_lib.escape(link, quote=True)}\">打开链接</a></p>"
            f"<p>{html_lib.escape(expiry_line)}</p>"
            f"<p>{html_lib.escape(footer)}</p></div>"
        )
        return subject, html, text
    if mail_type == "alert":
        title = _one_line(context.get("title") or "告警", limit=200)
        subject = _one_line(f"[{site}] {title}", limit=200)
        detail = context.get("detail") if isinstance(context.get("detail"), Mapping) else {}
        lines = [title]
        for key, value in detail.items():
            if key == "recipients":
                continue
            lines.append(f"{key}: {_one_line(value, limit=200)}")
        text = "\n".join(lines)[:4000] + "\n"
        return subject, _html_lines(lines[:100]), text
    raise templates.TemplateError("invalid_mail_type", "mail_type")


def _prepare_content(
    store: Any,
    mail_type: str,
    recipient: str,
    template_key: str | None,
    context: Mapping[str, Any] | None,
    template_version: int | None,
    settings: Mapping[str, Any],
) -> tuple[str, int | None, str, str, str, dict[str, str]]:
    """返回 (resolved_template_key, version, subject, html, text, context)。"""
    if template_key is None and mail_type in TEMPLATE_KEYS:
        template_key = mail_type
    if template_key is not None and template_key not in TEMPLATE_KEYS:
        raise templates.TemplateError("invalid_template_key", "template_key")

    if template_key is not None:
        templates.init_default_templates(store, actor="system")
        stored = store.get_mail_template(template_key)
        if stored is None:
            raise templates.TemplateError("invalid_template_key", "template_key")
        version = int(template_version) if template_version is not None else int(stored["version"])
        merged_context = _default_context(settings, context)
        rendered = templates.render_template(stored, merged_context, settings.get("public_base_url"))
        return template_key, version, rendered["subject"], rendered["html"], rendered["text"], merged_context

    merged_context = _default_context(settings, context)
    subject, html, text = _render_builtin(mail_type, settings, merged_context)
    return template_key, None, subject, html, text, merged_context


def _check_enqueue_ready(store: Any, env: Mapping[str, Any] | None) -> dict[str, Any]:
    settings = _store_settings(store)
    if not settings or not bool(settings.get("enabled")) or validate_settings_complete(settings):
        raise MailServiceError("mail_not_configured")
    if not secret_key_available(env):
        raise MailServiceError("mail_secret_key_unavailable")
    return settings


def enqueue_system_mail(
    store: Any,
    mail_type: str,
    recipient: str,
    template_key: str | None = None,
    context: Mapping[str, Any] | None = None,
    related_kind: str | None = None,
    related_id: str | None = None,
    template_version: int | None = None,
    *,
    env: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if mail_type not in MAIL_TYPES:
        raise MailServiceError("invalid_mail_type")
    try:
        normalized_recipient = normalize_email(recipient)
    except AuthError:
        raise MailServiceError("invalid_recipient")
    settings = _check_enqueue_ready(store, env)

    render_error: templates.TemplateError | None = None
    content: tuple[str | None, int | None, str, str, str, dict[str, str]] | None = None
    try:
        content = _prepare_content(
            store, mail_type, normalized_recipient, template_key, context, template_version, settings,
        )
    except templates.TemplateError as exc:
        render_error = exc
        if template_key is None and mail_type in TEMPLATE_KEYS:
            template_key = mail_type
        version = template_version
        if template_key in TEMPLATE_KEYS:
            try:
                existing = store.get_mail_template(template_key)
                if existing is not None and version is None:
                    version = int(existing["version"])
            except Exception:  # noqa: BLE001
                pass

    if render_error is not None:
        delivery = store.enqueue_mail_delivery(
            mail_type, normalized_recipient,
            template_key=template_key if template_key in TEMPLATE_KEYS else None,
            template_version=version if template_key in TEMPLATE_KEYS else None,
            related_kind=related_kind, related_id=related_id,
        )
        claimed = store.claim_mail_delivery(delivery["id"], lease_seconds=LEASE_SECONDS)
        if claimed is not None:
            store.mark_mail_delivery_failed(delivery["id"], "mail_template_invalid")
        return store.get_mail_delivery(delivery["id"]) or delivery

    assert content is not None
    resolved_key, version, subject, html, text, _merged = content
    delivery = store.enqueue_mail_delivery(
        mail_type, normalized_recipient,
        template_key=resolved_key if resolved_key in TEMPLATE_KEYS else None,
        template_version=version if resolved_key in TEMPLATE_KEYS else None,
        related_kind=related_kind, related_id=related_id,
    )
    _register_payload(
        RenderedMail(
            delivery_id=delivery["id"],
            mail_type=mail_type,
            recipient_email=normalized_recipient,
            from_address=str(settings.get("from_address") or "").strip(),
            from_name=str(settings.get("from_name") or ""),
            reply_to=str(settings.get("reply_to") or "").strip() or None,
            subject=subject,
            text_body=text,
            html_body=html,
        )
    )
    return delivery


def enqueue_password_reset(
    store: Any,
    recipient: str,
    token: str,
    *,
    login_name: str | None = None,
    expires_minutes: int | None = None,
    related_id: str | None = None,
    env: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "token": token,
        "login_name": login_name or "",
    }
    if expires_minutes is not None:
        context["expires_minutes"] = expires_minutes
    return enqueue_system_mail(
        store, "password_reset", recipient, None, context,
        related_kind="password_reset", related_id=related_id, env=env,
    )


def enqueue_alert(
    store: Any,
    recipient: str,
    title: str,
    detail: Mapping[str, Any] | None = None,
    *,
    related_id: str | None = None,
    env: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    context = {"title": title, "detail": dict(detail or {})}
    return enqueue_system_mail(
        store, "alert", recipient, None, context,
        related_kind="alert_event", related_id=related_id, env=env,
    )


# ─── 投递 worker ─────────────────────────────────────────────────


def run_delivery_once(
    store: Any,
    sender: MailSender | None = None,
    *,
    env: Mapping[str, Any] | None = None,
    max_attempts: int = MAX_DELIVERY_ATTEMPTS,
    lease_seconds: int = LEASE_SECONDS,
) -> dict[str, Any] | None:
    claimed = store.claim_next_mail_delivery(lease_seconds=lease_seconds)
    if claimed is None:
        return None
    delivery_id = claimed["id"]
    attempts = int(claimed.get("attempts") or 1)

    payload = get_pending_payload(delivery_id)
    if payload is None:
        store.mark_mail_delivery_failed(delivery_id, "mail_content_unavailable")
        return {
            "delivery_id": delivery_id,
            "status": "failed",
            "attempts": attempts,
            "error": "mail_content_unavailable",
        }

    code: str | None = None
    try:
        actual_sender = sender
        if actual_sender is None:
            settings = _store_settings(store)
            if not settings:
                raise MailServiceError("mail_not_configured")
            actual_sender = sender_from_settings(settings, env=env)
        actual_sender.send(payload)
    except (MailDeliveryError, MailServiceError, MailSecretError) as exc:
        code = getattr(exc, "code", "smtp_send_failed")
    except Exception:  # noqa: BLE001 - 脱敏兜底，不记录原始异常文本
        code = "smtp_send_failed"

    if code is None:
        store.mark_mail_delivery_sent(delivery_id)
        _drop_payload(delivery_id)
        return {"delivery_id": delivery_id, "status": "sent", "attempts": attempts, "error": None}

    if attempts >= max_attempts:
        store.mark_mail_delivery_failed(delivery_id, code)
        return {"delivery_id": delivery_id, "status": "failed", "attempts": attempts, "error": code}
    delay = min(RETRY_BASE_SECONDS * (2 ** max(attempts - 1, 0)), RETRY_MAX_SECONDS)
    store.schedule_mail_delivery_retry(delivery_id, code, store.now() + delay)
    return {"delivery_id": delivery_id, "status": "retry", "attempts": attempts, "error": code}


_WORKER_LOCK = threading.Lock()
_WORKER_THREAD: threading.Thread | None = None
_WORKER_STOP: threading.Event | None = None


def worker_running() -> bool:
    thread = _WORKER_THREAD
    return bool(thread is not None and thread.is_alive())


def _resolve_worker_store(target: Any, store_provider: Callable[[], Any] | None) -> Any | None:
    if store_provider is not None:
        return store_provider()
    if target is not None and hasattr(target, "get_mail_settings_internal"):
        return target
    if callable(target):
        return target()
    if target is not None:
        admin_db = getattr(target, "ADMIN_DB", None)
        if not admin_db:
            try:
                raw = target._get_auth_store()
            except Exception:  # noqa: BLE001
                raw = None
            admin_db = getattr(raw, "path", None) or admin_db
        if admin_db:
            return onboarding_store_for(None, str(admin_db))
    raise MailServiceError("mail_not_configured")


def start_worker(
    target: Any = None,
    *,
    store_provider: Callable[[], Any] | None = None,
    sender_factory: Callable[[Any], MailSender | None] | None = None,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    env: Mapping[str, Any] | None = None,
) -> bool:
    """启动后台投递线程；已运行时幂等返回 False。"""
    global _WORKER_THREAD, _WORKER_STOP
    with _WORKER_LOCK:
        if worker_running():
            return False
        stop_event = threading.Event()
        _WORKER_STOP = stop_event

        def loop() -> None:
            while not stop_event.is_set():
                try:
                    store = _resolve_worker_store(target, store_provider)
                    if store is None:
                        stop_event.wait(poll_interval)
                        continue
                    sender = sender_factory(store) if sender_factory is not None else None
                    result = run_delivery_once(store, sender=sender, env=env)
                    if result is None:
                        stop_event.wait(poll_interval)
                except Exception as exc:  # noqa: BLE001 - worker 不崩溃、不泄露细节
                    logger.warning("mail worker iteration failed: %s", type(exc).__name__)
                    stop_event.wait(poll_interval)

        thread = threading.Thread(target=loop, name="admin-mail-worker", daemon=True)
        _WORKER_THREAD = thread
        thread.start()
        return True


def stop_worker(timeout: float = 5.0) -> None:
    global _WORKER_THREAD, _WORKER_STOP
    with _WORKER_LOCK:
        thread = _WORKER_THREAD
        stop_event = _WORKER_STOP
        _WORKER_STOP = None
        if stop_event is not None:
            stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=timeout)
    with _WORKER_LOCK:
        if _WORKER_THREAD is thread and (thread is None or not thread.is_alive()):
            _WORKER_THREAD = None
