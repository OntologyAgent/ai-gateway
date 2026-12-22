"""写表单定义与元数据共用的常量/选项与小工具（从 chat_write 抽出，保持逐字一致）。"""

from __future__ import annotations

from server.auth.permissions import (
    INTERNAL_ROLES,
    ROLES_ZH,
)


PRICE_NATIVE_OPTIONS = (("", "不限（通用兜底）"), ("anthropic_messages", "Anthropic Messages"), ("openai_chat", "OpenAI Chat"), ("openai_responses", "OpenAI Responses"))


def _field(name, label, *, required=False, placeholder="", kind="text", options=(), help_text=""):
    item = {"name": name, "label": label, "placeholder": placeholder, "required": required, "type": kind}
    if options:
        item["options"] = [{"value": value, "label": label_} for value, label_ in options]
        item["enum"] = [value for value, _ in options]
    if help_text:
        item["help"] = help_text
    return item


ORG_KINDS = ("internal", "external")
SUBJECT_KINDS = ("person", "agent")
NATIVE_FORMATS = ("anthropic_messages", "openai_chat", "openai_responses")
MODALITIES = ("text", "image", "audio", "video", "file")



ACCOUNT_ROLE_OPTIONS: tuple[tuple[str, str], ...] = tuple(
    (role, ROLES_ZH.get(role, role))
    for role in ("internal_readonly", "ops", "cost_admin", "platform_admin")
    if role in INTERNAL_ROLES
)
ACCOUNT_STATUS_TEXT = {"invited": "待激活", "active": "已激活", "disabled": "已停用"}
ACCOUNT_KIND_TEXT = {"internal": "内部账号", "external": "外部账号"}
