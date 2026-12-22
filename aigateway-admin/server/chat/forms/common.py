"""写表单定义与元数据共用的常量/选项与小工具（从 chat_write 抽出，保持逐字一致）。"""

from __future__ import annotations

from server.pricing import engine as pricing_engine_service
from server.subscriptions import service as subscription_service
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


RULE_MODEL_TYPE_LABELS = {
    "rule_set": "组合规则集（rule_set）",
    "unit": "unit · 数量 × 单价",
    "tiered_graduated": "tiered_graduated · 累进分档",
    "tiered_volume": "tiered_volume · 整单跳档",
    "bulk": "bulk · 整单跳档（别名）",
    "package": "package · 按包取整",
    "percentage": "percentage · 按基数百分比",
    "dimensional_matrix": "dimensional_matrix · 多维查表",
    "allowance": "allowance · 免费额度",
    "free": "free · 免费",
    "fixed_fee": "fixed_fee · 固定费用",
    "cel_expression": "cel_expression · CEL 表达式",
}


def _rule_model_type_options() -> tuple:
    return tuple(
        (name, RULE_MODEL_TYPE_LABELS.get(name, name))
        for name in pricing_engine_service.PRICING_MODEL_TYPES
    )


_SUBSCRIPTION_SCOPE_OPTIONS = (
    ("provider_id", "接入方"),
    ("endpoint_id", "接入点"),
    ("virtual_key", "虚拟密钥"),
    ("org", "组织"),
    ("subject", "主体"),
)
_SUBSCRIPTION_SCOPE_KINDS = tuple(value for value, _label in _SUBSCRIPTION_SCOPE_OPTIONS)
def _template_catalog() -> tuple[list[dict], str | None]:
    try:
        result = subscription_service.list_templates()
    except subscription_service.SubscriptionError as exc:
        return [], exc.detail
    except Exception as exc:  # noqa: BLE001
        return [], "订阅模板读不了（%s）" % type(exc).__name__
    return list(result.get("templates") or []), None


def _subscription_template_options() -> tuple:
    templates, _err = _template_catalog()
    return tuple(
        (
            item["template_id"],
            "%s · %s" % (item.get("provider_name") or item.get("preset_id") or "", item.get("name") or item["template_id"]),
        )
        for item in templates
    )


