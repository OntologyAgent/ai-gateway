"""系统邮件邀请模板：默认值、变量白名单、安全校验、上下文转义渲染与版本保存。

规则来源 `kitty-specs/.../contracts/mail-templates.md`。模板保存前校验一次，渲染时再次校验；
任何校验或渲染失败都按失败关闭处理，不发送邮件、不写投递记录。
"""

from __future__ import annotations

import html as html_lib
import re
from collections.abc import Mapping
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

TEMPLATE_KEYS = ("account_invite", "organization_invite", "team_invite")

ALLOWED_VARIABLES = (
    "site_name",
    "recipient_email",
    "inviter_name",
    "invitation_link",
    "expires_at",
    "organization_name",
    "team_name",
    "role_name",
    "invitation_scope",
    "support_contact",
    # 对齐说明：contracts/mail-templates.md §2 表格只列 support_contact，
    # 但 §3 规定 a[href] 允许 mailto:{{support_email}}。白名单同时接受两者作为
    # 同义变量，GET /api/onboarding/mail/templates 的 allowed_variables 也会返回两者。
    "support_email",
)

SUBJECT_MAX_LENGTH = 200
BODY_MAX_LENGTH = 50_000

ALLOWED_HTML_TAGS = frozenset(
    {
        "p", "br", "strong", "em", "ul", "ol", "li",
        "h1", "h2", "h3", "h4", "h5", "h6", "span", "a", "div", "hr",
    }
)
_VOID_HTML_TAGS = frozenset({"br", "hr"})
_ALLOWED_HREF_PATTERNS = (
    re.compile(r"^\{\{\s*invitation_link\s*\}\}$"),
    re.compile(r"^mailto:\{\{\s*support_email\s*\}\}$"),
    re.compile(r"^mailto:\{\{\s*support_contact\s*\}\}$"),
)
_DANGEROUS_PROTOCOL_RE = re.compile(r"(?<![a-z0-9])(javascript|data|vbscript):")
_VAR_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SUBSTITUTION_RE = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")

_DEFAULT_TEXT = (
    "你好，{{recipient_email}}：\n\n"
    "{{site_name}} 邀请你（范围：{{invitation_scope}}，角色：{{role_name}}）"
    "${target_suffix}\n"
    "请打开以下链接设置密码并接受邀请：\n"
    "{{invitation_link}}\n\n"
    "链接有效期至：{{expires_at}}\n"
    "邀请人：{{inviter_name}}\n"
    "如有疑问请联系：{{support_contact}}\n\n"
    "链接只能使用一次。如果不是你本人，请忽略此邮件。\n"
)

_DEFAULT_HTML = (
    "<div>"
    "<p>你好，{{recipient_email}}：</p>"
    "<p><strong>{{site_name}}</strong> 邀请你加入（范围：{{invitation_scope}}，"
    "角色：{{role_name}}）${target_suffix}</p>"
    "<p><a href=\"{{invitation_link}}\">接受邀请并设置密码</a></p>"
    "<p>链接有效期至：{{expires_at}}</p>"
    "<p>邀请人：{{inviter_name}}</p>"
    "<p>如有疑问请联系：{{support_contact}}</p>"
    "<hr/>"
    "<p>链接只能使用一次。如果不是你本人，请忽略此邮件。</p>"
    "</div>"
)


def _default_templates() -> dict[str, dict[str, str]]:
    return {
        "account_invite": {
            "subject": "[{{site_name}}] 邀请你加入管理面",
            "html_body": _DEFAULT_HTML.replace("${target_suffix}", ""),
            "text_body": _DEFAULT_TEXT.replace("${target_suffix}", ""),
        },
        "organization_invite": {
            "subject": "[{{site_name}}] 邀请你加入组织 {{organization_name}}",
            "html_body": _DEFAULT_HTML.replace("${target_suffix}", "，组织：{{organization_name}}"),
            "text_body": _DEFAULT_TEXT.replace("${target_suffix}", "\n组织：{{organization_name}}"),
        },
        "team_invite": {
            "subject": "[{{site_name}}] 邀请你加入团队 {{team_name}}",
            "html_body": _DEFAULT_HTML.replace("${target_suffix}", "，团队：{{team_name}}"),
            "text_body": _DEFAULT_TEXT.replace("${target_suffix}", "\n团队：{{team_name}}"),
        },
    }


DEFAULT_TEMPLATES: dict[str, dict[str, str]] = _default_templates()


class TemplateError(Exception):
    """模板校验/渲染的稳定错误；`code`/`field` 用于 API 响应。"""

    def __init__(self, code: str, field: str = "", message: str = ""):
        self.code = code
        self.field = field
        self.message = message or _ERROR_MESSAGES.get(code, "模板无效。")
        super().__init__(self.message)


_ERROR_MESSAGES = {
    "invalid_template_key": "模板键无效。",
    "subject_invalid": "邮件主题无效。",
    "html_invalid": "HTML 正文包含不允许的结构。",
    "text_invalid": "纯文本正文无效。",
    "unknown_variable": "模板包含未知或非法变量。",
    "missing_invitation_link": "正文必须包含 {{invitation_link}}。",
    "public_base_url_invalid": "访问地址必须是合法的 http/https 绝对地址。",
    "missing_invitation_token": "缺少邀请令牌，无法生成邀请链接。",
    "missing_variable": "渲染上下文缺少模板变量。",
    "invalid_variable_value": "模板变量值无效。",
    "rendered_template_invalid": "渲染后的主题无效。",
}


def default_templates() -> dict[str, dict[str, str]]:
    """返回三类默认模板的深拷贝，避免调用方修改模块常量。"""
    return {
        key: {field: value for field, value in tpl.items()}
        for key, tpl in DEFAULT_TEMPLATES.items()
    }


def get_default_template(template_key: str) -> dict[str, str]:
    if template_key not in TEMPLATE_KEYS:
        raise TemplateError("invalid_template_key", "template_key")
    return dict(DEFAULT_TEMPLATES[template_key])


def sample_context() -> dict[str, str]:
    """预览样例上下文；token 明确不是真实令牌。"""
    return {
        "site_name": "AI Gateway",
        "recipient_email": "user@example.com",
        "inviter_name": "平台管理员",
        "expires_at": "2026-12-31 12:00 UTC",
        "organization_name": "示例组织",
        "team_name": "示例团队",
        "role_name": "成员",
        "invitation_scope": "账号激活",
        "support_contact": "support@example.com",
        "support_email": "support@example.com",
        "invitation_link": "https://admin.example.com/accept-invite#token=preview-token-not-real",
        "token": "preview-token-not-real",
    }


def _extract_variables(text: str, field: str) -> list[str]:
    if not isinstance(text, str):
        raise TemplateError(_field_code(field), field)
    if "{%" in text or "%}" in text or "{#" in text or "#}" in text:
        raise TemplateError("unknown_variable", field)
    variables: list[str] = []
    index = 0
    while True:
        start = text.find("{{", index)
        if start < 0:
            break
        end = text.find("}}", start + 2)
        if end < 0:
            raise TemplateError("unknown_variable", field)
        inner = text[start + 2 : end]
        if "{" in inner or "}" in inner:
            raise TemplateError("unknown_variable", field)
        name = inner.strip()
        if not name or not _VAR_NAME_RE.match(name) or name not in ALLOWED_VARIABLES:
            raise TemplateError("unknown_variable", field)
        variables.append(name)
        index = end + 2
    remaining = _SUBSTITUTION_RE.sub("", text)
    if "{{" in remaining or "}}" in remaining or "{" in remaining or "}" in remaining:
        raise TemplateError("unknown_variable", field)
    return variables


def _field_code(field: str) -> str:
    if field == "subject":
        return "subject_invalid"
    if field == "html_body":
        return "html_invalid"
    return "text_invalid"


class _HtmlSafetyValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []

    def _check_tag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in ALLOWED_HTML_TAGS:
            self.problems.append(f"tag:{tag}")
            return
        if tag == "a":
            allowed = [name for name, _ in attrs]
            if allowed != ["href"]:
                self.problems.append("a:attrs")
                return
            href = (attrs[0][1] or "").strip()
            if not any(pattern.match(href) for pattern in _ALLOWED_HREF_PATTERNS):
                self.problems.append("a:href")
            return
        if attrs:
            self.problems.append(f"{tag}:attrs")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_tag(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_tag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag not in ALLOWED_HTML_TAGS:
            self.problems.append(f"end:{tag}")

    def handle_comment(self, data: str) -> None:
        self.problems.append("comment")

    def handle_decl(self, decl: str) -> None:
        self.problems.append("decl")

    def handle_pi(self, data: str) -> None:
        self.problems.append("pi")

    def unknown_decl(self, data: str) -> None:
        self.problems.append("unknown_decl")


def _has_dangerous_protocol(html_body: str) -> bool:
    candidates = [html_body.lower(), html_lib.unescape(html_body).lower()]
    for candidate in candidates:
        compact = re.sub(r"\s+", "", candidate)
        if _DANGEROUS_PROTOCOL_RE.search(compact):
            return True
    return False


def validate_template(
    template_key: str, subject: Any, html_body: Any, text_body: Any,
) -> dict[str, str]:
    if template_key not in TEMPLATE_KEYS:
        raise TemplateError("invalid_template_key", "template_key")
    if not isinstance(subject, str) or not isinstance(html_body, str) or not isinstance(text_body, str):
        raise TemplateError("invalid_mail_template", "", "模板内容必须是字符串。")

    if len(subject) < 1 or len(subject) > SUBJECT_MAX_LENGTH or subject.strip() == "":
        raise TemplateError("subject_invalid", "subject")
    if "\r" in subject or "\n" in subject:
        raise TemplateError("subject_invalid", "subject")
    subject_vars = _extract_variables(subject, "subject")
    if "invitation_link" in subject_vars:
        raise TemplateError("subject_invalid", "subject", "主题不能包含邀请链接变量。")

    if len(html_body) < 1 or len(html_body) > BODY_MAX_LENGTH:
        raise TemplateError("html_invalid", "html_body")
    if _has_dangerous_protocol(html_body):
        raise TemplateError("html_invalid", "html_body")
    parser = _HtmlSafetyValidator()
    try:
        parser.feed(html_body)
        parser.close()
    except Exception:  # noqa: BLE001 - 解析器异常按失败关闭
        raise TemplateError("html_invalid", "html_body")
    if parser.problems:
        raise TemplateError("html_invalid", "html_body")
    html_vars = _extract_variables(html_body, "html_body")
    if "invitation_link" not in html_vars:
        raise TemplateError("missing_invitation_link", "html_body")

    if len(text_body) < 1 or len(text_body) > BODY_MAX_LENGTH:
        raise TemplateError("text_invalid", "text_body")
    text_vars = _extract_variables(text_body, "text_body")
    if "invitation_link" not in text_vars:
        raise TemplateError("missing_invitation_link", "text_body")

    return {
        "template_key": template_key,
        "subject": subject,
        "html_body": html_body,
        "text_body": text_body,
    }


def validate_public_base_url(value: Any) -> str:
    if not isinstance(value, str):
        raise TemplateError("public_base_url_invalid", "public_base_url")
    raw = value.strip()
    if not raw or any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise TemplateError("public_base_url_invalid", "public_base_url")
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise TemplateError("public_base_url_invalid", "public_base_url")
    if parts.scheme not in ("http", "https"):
        raise TemplateError("public_base_url_invalid", "public_base_url")
    if not parts.netloc or parts.username is not None or parts.password is not None:
        raise TemplateError("public_base_url_invalid", "public_base_url")
    if "@" in parts.netloc:
        raise TemplateError("public_base_url_invalid", "public_base_url")
    if parts.query or parts.fragment or raw.endswith("?") or raw.endswith("#") or "#" in raw or "?" in raw:
        raise TemplateError("public_base_url_invalid", "public_base_url")
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def build_invitation_link(public_base_url: Any, token: Any, *, path: str = "/accept-invite") -> str:
    base = validate_public_base_url(public_base_url)
    if not isinstance(token, str) or not token:
        raise TemplateError("missing_invitation_token", "token")
    encoded = quote(token, safe="")
    return f"{base}{path}#token={encoded}"


def _single_line(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", value)


def _render(text: str, values: Mapping[str, str], *, mode: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        value = values[name]
        if mode == "html":
            return html_lib.escape(value, quote=True)
        if mode == "subject":
            return _single_line(value)
        if name == "invitation_link":
            return value
        return _single_line(value)

    return _SUBSTITUTION_RE.sub(replace, text)


def render_template(
    template: Mapping[str, Any], context: Mapping[str, Any], public_base_url: Any,
) -> dict[str, str]:
    """校验并按上下文渲染模板；返回 `{subject, html, text}`，不写日志/投递记录。"""
    if not isinstance(template, Mapping):
        raise TemplateError("invalid_mail_template", "", "模板内容无效。")
    subject = template.get("subject")
    html_body = template.get("html_body")
    text_body = template.get("text_body")
    validate_template("account_invite", subject, html_body, text_body)
    base = validate_public_base_url(public_base_url)
    if not isinstance(context, Mapping):
        raise TemplateError("missing_variable", "context")

    token = context.get("token")
    if not isinstance(token, str) or not token:
        token = context.get("invitation_token")
    if not isinstance(token, str) or not token:
        raise TemplateError("missing_invitation_token", "token")

    required = set(
        _extract_variables(subject, "subject")
        + _extract_variables(html_body, "html_body")
        + _extract_variables(text_body, "text_body")
    )
    values: dict[str, str] = {}
    for name in required:
        if name == "invitation_link":
            continue
        value = context.get(name)
        if value is None:
            raise TemplateError("missing_variable", name, f"缺少模板变量：{name}")
        if not isinstance(value, str):
            raise TemplateError("invalid_variable_value", name, f"模板变量必须是字符串：{name}")
        values[name] = value
    values["invitation_link"] = build_invitation_link(base, token)

    rendered_subject = _render(subject, values, mode="subject")[:SUBJECT_MAX_LENGTH]
    if "\r" in rendered_subject or "\n" in rendered_subject:
        raise TemplateError("rendered_template_invalid", "subject")
    rendered_html = _render(html_body, values, mode="html")
    rendered_text = _render(text_body, values, mode="text")
    return {"subject": rendered_subject, "html": rendered_html, "text": rendered_text}


def init_default_templates(store: Any, *, actor: str | None = None) -> list[dict[str, Any]]:
    """在仓储中幂等初始化三类默认模板（版本 1）。"""
    return store.ensure_default_templates(default_templates(), actor=actor)


def save_template(
    store: Any,
    template_key: str,
    subject: str,
    html_body: str,
    text_body: str,
    *,
    actor: str | None = None,
) -> dict[str, Any]:
    validate_template(template_key, subject, html_body, text_body)
    init_default_templates(store, actor=actor)
    return store.save_mail_template(template_key, subject, html_body, text_body, actor=actor)


def reset_template(store: Any, template_key: str, *, actor: str | None = None) -> dict[str, Any]:
    default = get_default_template(template_key)
    validate_template(template_key, default["subject"], default["html_body"], default["text_body"])
    init_default_templates(store, actor=actor)
    return store.reset_mail_template(template_key, default, actor=actor)
