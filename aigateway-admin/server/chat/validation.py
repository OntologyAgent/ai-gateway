"""写表单值的服务端校验（从 chat_write.validate_values 拆出：通用字段循环 + 按 kind 处理函数表）。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from server.core.catalog_schema import PRICE_CURRENCIES
from server.system.alerts import CHANNEL_KINDS, EMAIL_RE, ENV_REF_RE, RULE_KINDS
from server.chat.forms.common import _template_catalog
from server.chat.prefills.pricing_prefills import _parse_price_time
from server.chat.prefills.subscription_prefills import (
    _SUBSCRIPTION_ID_RE,
    _decimal_to_micros,
    _valid_date,
)

from server.pricing import billing_plans as billing_plans_service
from server.pricing import credit_packs as credit_packs_service
from server.pricing import engine as pricing_engine_service
from server.pricing import fees as pricing_fees_service
from server.subscriptions import cost as subscription_cost_service


def _field_errors(meta: dict, values: dict, *, partial: bool = False) -> list[str]:
    errors: list[str] = []
    for field in meta.get("fields") or []:
        name = field["name"]
        raw = values.get(name)
        text = "" if raw is None else str(raw).strip()
        if field.get("required") and not text:
            if not partial:
                errors.append(field["label"] + " 必填")
            continue
        enum = field.get("enum")
        if enum and text and text not in enum:
            errors.append(field["label"] + " 只能是 " + " / ".join(enum))
        if field["name"] in ("priority", "context_window", "max_output_tokens") and text:
            try:
                number = int(text)
            except ValueError:
                errors.append(field["label"] + " 要是整数")
                continue
            if number < 0:
                errors.append(field["label"] + " 不能是负数")
    return errors


def _validate_tracking_run(values: dict, errors: list[str]) -> None:
    provider_id = str(values.get("provider_id") or "").strip()
    source_id = str(values.get("source_id") or "").strip()
    if provider_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        errors.append("接入方编号 非法（1 到 64 字节，只含小写字母、数字和 - _）")
    if source_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", source_id):
        errors.append("数据源编号 非法（1 到 64 字节，只含小写字母、数字和 - _）")
    if source_id and not provider_id:
        errors.append("填数据源编号时必须同时填接入方编号")


def _validate_tracking_proposal(values: dict, errors: list[str]) -> None:
    pid = str(values.get("proposal_id") or "").strip()
    if pid and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", pid):
        errors.append("提案编号 非法（1 到 64 字节，只含字母、数字和 - _）")
    reason_text = str(values.get("reason") or "").strip()
    if len(reason_text) > 500:
        errors.append("理由 最长 500 个字（现在 %d 个）" % len(reason_text))
    if any((ord(ch) < 32 or ord(ch) == 127) and ch not in "\n\t" for ch in reason_text):
        errors.append("理由 不能包含控制字符")


def _validate_key_rotate(values: dict, errors: list[str], *, partial: bool = False) -> None:
    grace_text = str(values.get("grace_hours") or "").strip()
    if not (partial and not grace_text):
        try:
            hours = float(grace_text)
        except (TypeError, ValueError):
            errors.append("旧密钥宽限期（小时） 要是数字")
        else:
            if not (0 < hours <= 8760):
                errors.append("旧密钥宽限期（小时） 要在 0 到 8760 之间")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("新密钥备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_org_upsert(values: dict, errors: list[str]) -> None:
    center = str(values.get("cost_center") or "").strip()
    if len(center) > 64:
        errors.append("成本中心 最长 64 个字（现在 %d 个）" % len(center))


def _validate_dictionary(values: dict, errors: list[str]) -> None:
    item_id = str(values.get("id") or "").strip()
    if item_id and not re.fullmatch(r"[A-Za-z0-9._/:-]{1,64}", item_id):
        errors.append("条目编号 非法（1 到 64 字节，只含字母、数字和 - _ . / :）")
    name_text = str(values.get("name") or "").strip()
    if len(name_text) > 64:
        errors.append("名称 最长 64 个字（现在 %d 个）" % len(name_text))


def _validate_setting_upsert(values: dict, errors: list[str]) -> None:
    from server.usage.summary import parse_offset_minutes
    value_text = str(values.get("value") or "").strip()
    if value_text and parse_offset_minutes(value_text) is None:
        errors.append("新的统计时区 要是 UTC 或 ±HH:MM（范围 -12:00～+14:00）")


def _validate_price_publish(values: dict, errors: list[str]) -> None:
    item_id = str(values.get("id") or "").strip()
    if item_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", item_id):
        errors.append("价格条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = str(values.get("provider_id") or "").strip()
    if provider_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        errors.append("服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    model_name = str(values.get("model") or "").strip()
    if len(model_name) > 128:
        errors.append("模型名 最长 128 个字符（现在 %d 个）" % len(model_name))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in model_name):
        errors.append("模型名 不能有控制字符")
    currency = str(values.get("currency") or "").strip().upper() or "USD"
    if currency not in PRICE_CURRENCIES:
        errors.append("币种 只能是 USD / CNY")
    for key, label in (
        ("input_price_micros", "输入单价"),
        ("output_price_micros", "输出单价"),
        ("cache_read_price_micros", "缓存读取单价"),
        ("cache_write_price_micros", "缓存写入单价"),
    ):
        text = str(values.get(key) or "").strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            errors.append(label + " 要是整数（1e-6 单位 / 百万 token）")
            continue
        if number < 0:
            errors.append(label + " 不能为负数")
        elif number > 1_000_000_000:
            errors.append(label + " 超出上限 1000000000（原币 1000 / 百万 token）")
    from_text = str(values.get("effective_from") or "").strip()
    from_dt = _parse_price_time(from_text) if from_text else None
    if from_text and (from_dt is None or from_dt.timestamp() < 0):
        errors.append("生效起 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
    to_text = str(values.get("effective_to") or "").strip()
    if to_text:
        to_dt = _parse_price_time(to_text)
        if to_dt is None or to_dt.timestamp() < 0:
            errors.append("生效止 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
        elif from_dt is not None and to_dt <= from_dt:
            errors.append("生效止 必须晚于生效起")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_model_alias_upsert(values: dict, errors: list[str]) -> None:
    for key, label in (("alias", "别名"), ("actual_model", "实际模型"), ("price_model", "计价模型")):
        text = str(values.get(key) or "").strip()
        if key == "price_model" and not text:
            continue
        if len(text) > 128:
            errors.append(label + " 最长 128 个字符（现在 %d 个）" % len(text))
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            errors.append(label + " 不能有控制字符")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_endpoint_price_binding_upsert(values: dict, errors: list[str]) -> None:
    for key, label in (("endpoint_id", "接入点编号"), ("price_id", "价格条目编号")):
        text = str(values.get(key) or "").strip()
        if text and not re.fullmatch(r"[a-z0-9_-]{1,64}", text):
            errors.append(label + " 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_endpoint_price_binding_remove(values: dict, errors: list[str]) -> None:
    text = str(values.get("endpoint_id") or "").strip()
    if text and not re.fullmatch(r"[a-z0-9_-]{1,64}", text):
        errors.append("接入点编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")


def _validate_price_rule_publish(values: dict, errors: list[str]) -> None:
    rule_id = str(values.get("id") or "").strip()
    if rule_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", rule_id):
        errors.append("规则条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = str(values.get("provider_id") or "").strip()
    if provider_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        errors.append("服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    model_name = str(values.get("model") or "").strip()
    if len(model_name) > 128:
        errors.append("模型名 最长 128 个字符（现在 %d 个）" % len(model_name))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in model_name):
        errors.append("模型名 不能有控制字符")
    currency = str(values.get("currency") or "").strip().upper() or "USD"
    if currency not in PRICE_CURRENCIES:
        errors.append("币种 只能是 USD / CNY")
    model_type = str(values.get("pricing_model_type") or "").strip() or "rule_set"
    rule_text = str(values.get("rule_json") or "").strip()
    rule_obj = None
    if rule_text:
        try:
            rule_obj = json.loads(rule_text)
        except ValueError:
            errors.append("规则内容（rule_json） 不是合法 JSON")
        else:
            if not isinstance(rule_obj, dict):
                errors.append("规则内容（rule_json） 必须是 JSON 对象（以 { 开头）")
                rule_obj = None
    if model_type not in pricing_engine_service.PRICING_MODEL_TYPES:
        errors.append("定价模型类型 只能是 " + " / ".join(pricing_engine_service.PRICING_MODEL_TYPES))
    elif rule_obj is not None:
        try:
            pricing_engine_service.validate_rule_document(model_type, rule_obj)
        except pricing_engine_service.PricingConfigError as exc:
            errors.append("规则内容（rule_json） 校验未通过：" + str(exc))
    base_price_id = str(values.get("base_price_id") or "").strip()
    if base_price_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", base_price_id):
        errors.append("基础价格编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    from_text = str(values.get("effective_from") or "").strip()
    from_dt = _parse_price_time(from_text) if from_text else None
    if from_text and (from_dt is None or from_dt.timestamp() < 0):
        errors.append("生效起 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
    to_text = str(values.get("effective_to") or "").strip()
    if to_text:
        to_dt = _parse_price_time(to_text)
        if to_dt is None or to_dt.timestamp() < 0:
            errors.append("生效止 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
        elif from_dt is not None and to_dt <= from_dt:
            errors.append("生效止 必须晚于生效起")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_provider_fee_publish(values: dict, errors: list[str]) -> None:
    item_id = str(values.get("id") or "").strip()
    if item_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", item_id):
        errors.append("费用条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = str(values.get("provider_id") or "").strip()
    if provider_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        errors.append("服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    name_text = str(values.get("name") or "").strip()
    if len(name_text) > 128:
        errors.append("费用名称 最长 128 个字（现在 %d 个）" % len(name_text))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name_text):
        errors.append("费用名称 不能有控制字符")
    group_text = str(values.get("stack_group") or "").strip()
    if group_text and not re.fullmatch(r"[a-z0-9_-]{1,64}", group_text):
        errors.append("分组 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    condition_text = str(values.get("condition_json") or "").strip()
    condition_obj = {}
    if condition_text:
        try:
            condition_obj = json.loads(condition_text)
        except ValueError:
            errors.append("条件内容（condition_json） 不是合法 JSON")
            condition_obj = None
        else:
            if not isinstance(condition_obj, dict):
                errors.append("条件内容（condition_json） 必须是 JSON 对象（以 { 开头）")
                condition_obj = None
    if isinstance(condition_obj, dict):
        for item in pricing_fees_service.validate_condition(condition_obj):
            errors.append("条件内容（condition_json） 校验未通过：" + item)
    effect_text = str(values.get("effect_json") or "").strip()
    effect_obj = None
    if effect_text:
        try:
            effect_obj = json.loads(effect_text)
        except ValueError:
            errors.append("效果内容（effect_json） 不是合法 JSON")
        else:
            if not isinstance(effect_obj, dict):
                errors.append("效果内容（effect_json） 必须是 JSON 对象（以 { 开头）")
                effect_obj = None
    if isinstance(effect_obj, dict):
        for item in pricing_fees_service.validate_effect(effect_obj):
            errors.append("效果内容（effect_json） 校验未通过：" + item)
    from_text = str(values.get("effective_from") or "").strip()
    from_dt = _parse_price_time(from_text) if from_text else None
    if from_text and (from_dt is None or from_dt.timestamp() < 0):
        errors.append("生效起 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
    to_text = str(values.get("effective_to") or "").strip()
    if to_text:
        to_dt = _parse_price_time(to_text)
        if to_dt is None or to_dt.timestamp() < 0:
            errors.append("生效止 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
        elif from_dt is not None and to_dt <= from_dt:
            errors.append("生效止 必须晚于生效起")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_billing_plan_publish(values: dict, errors: list[str], *, partial: bool = False) -> None:
    item_id = str(values.get("id") or "").strip()
    if item_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", item_id):
        errors.append("套餐编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = str(values.get("provider_id") or "").strip()
    if provider_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        errors.append("服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    product_line = str(values.get("product_line") or "").strip()
    if not product_line:
        if not partial:
            errors.append("产品线 必填")
    elif not re.fullmatch(r"[a-z0-9_-]{1,64}", product_line):
        errors.append("产品线非法（只允许小写字母、数字、- _，1 到 64 字节）")
    name_text = str(values.get("name") or "").strip()
    if len(name_text) > 128:
        errors.append("套餐名称 最长 128 个字（现在 %d 个）" % len(name_text))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name_text):
        errors.append("套餐名称 不能有控制字符")
    tier_text = str(values.get("tier") or "").strip()
    if len(tier_text) > 128:
        errors.append("档位 最长 128 个字（现在 %d 个）" % len(tier_text))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in tier_text):
        errors.append("档位 不能有控制字符")
    json_fields = (
        ("price_json", "价格内容（price_json）", billing_plans_service.validate_price),
        ("quotas_json", "额度池内容（quotas_json）", billing_plans_service.validate_quotas),
        ("credit_charge_json", "抵扣规则（credit_charge_json）", billing_plans_service.validate_credit_charge),
        ("rate_limits_json", "限速配置（rate_limits_json）", billing_plans_service.validate_rate_limits),
        ("overage_json", "超限配置（overage_json）", billing_plans_service.validate_overage),
        ("eligibility_json", "资格配置（eligibility_json）", billing_plans_service.validate_eligibility),
    )
    for key, label, validator in json_fields:
        text = str(values.get(key) or "").strip()
        if not text and partial:
            continue
        obj = {}
        if text:
            try:
                obj = json.loads(text)
            except ValueError:
                errors.append(label + " 不是合法 JSON")
                continue
            if not isinstance(obj, dict):
                errors.append(label + " 必须是 JSON 对象（以 { 开头）")
                continue
        for item in validator(obj):
            errors.append(label + " 校验未通过：" + item)
    from_text = str(values.get("effective_from") or "").strip()
    from_dt = _parse_price_time(from_text) if from_text else None
    if from_text and (from_dt is None or from_dt.timestamp() < 0):
        errors.append("生效起 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
    to_text = str(values.get("effective_to") or "").strip()
    if to_text:
        to_dt = _parse_price_time(to_text)
        if to_dt is None or to_dt.timestamp() < 0:
            errors.append("生效止 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
        elif from_dt is not None and to_dt <= from_dt:
            errors.append("生效止 必须晚于生效起")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_credit_pack_publish(values: dict, errors: list[str], *, partial: bool = False) -> None:
    item_id = str(values.get("id") or "").strip()
    if item_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", item_id):
        errors.append("积分包编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = str(values.get("provider_id") or "").strip()
    if provider_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        errors.append("服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    name_text = str(values.get("name") or "").strip()
    if len(name_text) > 128:
        errors.append("积分包名称 最长 128 个字（现在 %d 个）" % len(name_text))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name_text):
        errors.append("积分包名称 不能有控制字符")
    pack_kind = str(values.get("kind") or "").strip() or "pack"
    json_fields = (
        ("price_json", "价格内容（price_json）", credit_packs_service.validate_price),
        ("credits_json", "面额内容（credits_json）", lambda obj: credit_packs_service.validate_credits(obj, pack_kind)),
        ("validity_json", "有效期内容（validity_json）", credit_packs_service.validate_validity),
        ("limits_json", "购买限制（limits_json）", credit_packs_service.validate_limits),
        ("eligibility_json", "资格配置（eligibility_json）", credit_packs_service.validate_eligibility),
        ("application_json", "应用配置（application_json）", credit_packs_service.validate_application),
        ("refund_json", "退款配置（refund_json）", credit_packs_service.validate_refund),
    )
    for key, label, validator in json_fields:
        text = str(values.get(key) or "").strip()
        if not text and partial:
            continue
        obj = {}
        if text:
            try:
                obj = json.loads(text)
            except ValueError:
                errors.append(label + " 不是合法 JSON")
                continue
            if not isinstance(obj, dict):
                errors.append(label + " 必须是 JSON 对象（以 { 开头）")
                continue
        for item in validator(obj):
            errors.append(label + " 校验未通过：" + item)
    from_text = str(values.get("effective_from") or "").strip()
    from_dt = _parse_price_time(from_text) if from_text else None
    if from_text and (from_dt is None or from_dt.timestamp() < 0):
        errors.append("生效起 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
    to_text = str(values.get("effective_to") or "").strip()
    if to_text:
        to_dt = _parse_price_time(to_text)
        if to_dt is None or to_dt.timestamp() < 0:
            errors.append("生效止 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
        elif from_dt is not None and to_dt <= from_dt:
            errors.append("生效止 必须晚于生效起")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_subscription_create(values: dict, errors: list[str]) -> None:
    template_id = str(values.get("template_id") or "").strip()
    templates, template_err = _template_catalog()
    if template_err:
        errors.append("订阅模板不可用：" + template_err)
    else:
        by_id = {item["template_id"]: item for item in templates}
        template = by_id.get(template_id)
        if template_id and template is None:
            errors.append("没有这个订阅模板：" + template_id)
        term = str(values.get("term") or "").strip()
        if template is not None and term and term not in [item["term"] for item in template.get("terms") or []]:
            errors.append("该订阅模板不支持这个周期：" + term)
    sub_id = str(values.get("subscription_id") or "").strip()
    if sub_id and not _SUBSCRIPTION_ID_RE.fullmatch(sub_id):
        errors.append("订阅编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    date_text = str(values.get("date") or "").strip()
    if date_text and not _valid_date(date_text):
        errors.append("起始日期 要是 YYYY-MM-DD")
    account_ref = str(values.get("account_ref") or "").strip()
    if len(account_ref) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in account_ref):
        errors.append("服务商账号标识 最长 128 个字且不能有控制字符")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_subscription_binding(values: dict, errors: list[str]) -> None:
    holding_id = str(values.get("holding_id") or "").strip()
    if holding_id and not _SUBSCRIPTION_ID_RE.fullmatch(holding_id):
        errors.append("订阅编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    scope_value = str(values.get("scope_value") or "").strip()
    if len(scope_value) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in scope_value):
        errors.append("范围取值 最长 128 个字且不能有控制字符")


def _validate_subscription_cost_record(values: dict, errors: list[str]) -> None:
    period = str(values.get("period") or "").strip()
    if period and not subscription_cost_service.valid_period(period):
        errors.append("账期 必须是 YYYY-MM")
    amount = str(values.get("amount") or "").strip()
    if amount:
        micros = _decimal_to_micros(amount)
        if micros is None:
            errors.append("本期实际金额 要是非负数字（最多 6 位小数）")
        elif micros > 10 ** 12:
            errors.append("本期实际金额 超出上限（原币 1000000）")
    invoice = str(values.get("invoice_ref") or "")
    if len(invoice) > 128:
        errors.append("对账凭证号 最长 128 个字（现在 %d 个）" % len(invoice))
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_key_create(values: dict, errors: list[str], *, partial: bool = False) -> None:
    if not partial and not any(str(values.get(name) or "").strip() for name in ("user_id", "team_id", "agent_id")):
        errors.append("密钥必须至少给用户编号 / 团队编号 / Agent 编号之一（组织不是所有者）")
    for key, label in (
        ("project_id", "项目编号"),
        ("application_id", "应用编号"),
        ("tool_id", "工具编号"),
    ):
        text = str(values.get(key) or "").strip()
        if text and not re.fullmatch(r"[A-Za-z0-9._/:-]{1,64}", text):
            errors.append(label + " 非法（1 到 64 字节，只含字母、数字和 - _ . / :）")
    note_text = str(values.get("note") or "")
    if len(note_text) > 256:
        errors.append("备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_quota_upsert(values: dict, errors: list[str]) -> None:
    scope_kind = str(values.get("scope_kind") or "").strip()
    if scope_kind and scope_kind not in ("org", "team", "team_member", "project", "user", "key", "agent"):
        errors.append("范围类型 只能是 org / team / team_member / project / user / key")
    scope_id = str(values.get("scope_id") or "").strip()
    if scope_id and len(scope_id) > 64:
        errors.append("范围对象编号 最长 64 个字")
    for key, label in (
        ("max_amount_micros", "金额上限"),
        ("max_tokens", "令牌上限"),
        ("max_requests", "请求上限"),
        ("rpm", "每分钟请求数"),
        ("tpm", "每分钟令牌数"),
        ("concurrency", "并发上限"),
    ):
        text = str(values.get(key) or "").strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            errors.append(label + " 要是整数（留空继承 / 0 禁止 / -1 不限）")
            continue
        if number < -1:
            errors.append(label + " 只能是 -1、0 或正整数")
    reason = str(values.get("reason") or "")
    if len(reason) > 256:
        errors.append("理由 最长 256 个字（现在 %d 个）" % len(reason))


def _validate_quota_remove(values: dict, errors: list[str]) -> None:
    scope_kind = str(values.get("scope_kind") or "").strip()
    if scope_kind and scope_kind not in ("org", "team", "team_member", "project", "user", "key", "agent"):
        errors.append("范围类型 只能是 org / team / team_member / project / user / key")


def _validate_model_group_upsert(values: dict, errors: list[str]) -> None:
    group_id = str(values.get("id") or "").strip()
    if group_id and not re.fullmatch(r"[A-Za-z0-9._/:-]{1,64}", group_id):
        errors.append("模型组名 非法（1 到 64 字节）")
    description = str(values.get("description") or "")
    if len(description) > 512:
        errors.append("简介 最长 512 个字")
    for key, label in (
        ("sort_order", "排序值"),
        ("default_context_window", "默认上下文窗口"),
        ("default_max_output_tokens", "默认输出上限"),
    ):
        text = str(values.get(key) or "").strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            errors.append(label + " 要是整数")
            continue
        if number < 0:
            errors.append(label + " 不能是负数")


def _validate_key_set_expiry(values: dict, errors: list[str]) -> None:
    raw = str(values.get("expires_at") or "").strip()
    if not raw:
        return
    parsed = _parse_price_time(raw)
    if parsed is None:
        errors.append("到期时间 要是带时区的秒级 RFC 3339（留空表示永不过期）")
        return
    if parsed <= datetime.now(timezone.utc):
        errors.append("到期时间 必须晚于当前时刻；留空表示永不过期")


def _validate_alert_channel(values: dict, errors: list[str], *, partial: bool = False) -> None:
    item_id = str(values.get("id") or "").strip()
    if item_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", item_id):
        errors.append("渠道编号 非法（小写字母、数字、-、_，1–64）")
    kind = str(values.get("kind") or "").strip()
    if kind and kind not in CHANNEL_KINDS:
        errors.append("渠道类型 只能是 " + " / ".join(CHANNEL_KINDS))
    name = str(values.get("name") or "").strip()
    if len(name) > 64:
        errors.append("渠道名称 最长 64 字")
    if kind == "email":
        host = str(values.get("host") or "").strip()
        if (not partial or host) and (not host or any(ch.isspace() for ch in host)):
            errors.append("SMTP 主机 必填且不能含空白")
        port_text = str(values.get("port") or "465").strip()
        try:
            port = int(port_text)
        except ValueError:
            errors.append("SMTP 端口 要是 1–65535 的整数")
        else:
            if not (1 <= port <= 65535):
                errors.append("SMTP 端口 要是 1–65535 的整数")
        sender = str(values.get("from") or "").strip()
        if (not partial or sender) and not EMAIL_RE.match(sender):
            errors.append("发件人邮箱 格式不正确")
        ref = str(values.get("password_ref") or "").strip()
        if (not partial or ref) and not ENV_REF_RE.match(ref):
            errors.append("SMTP 口令环境变量名 必须是大写字母开头的环境变量名")
        for recipient in [item.strip() for item in str(values.get("to") or "").split(",") if item.strip()]:
            if not EMAIL_RE.match(recipient):
                errors.append("收件人邮箱 格式不正确：" + recipient)
        tls = str(values.get("tls") or "ssl").strip()
        if tls not in ("ssl", "starttls", "none"):
            errors.append("传输加密 只能是 ssl / starttls / none")
    elif kind in ("webhook", "feishu", "wecom"):
        ref = str(values.get("url_ref") or "").strip()
        if (not partial or ref) and not ENV_REF_RE.match(ref):
            errors.append("回调地址环境变量名 必须是大写字母开头的环境变量名")


def _validate_alert_rule(values: dict, errors: list[str]) -> None:
    item_id = str(values.get("id") or "").strip()
    if item_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", item_id):
        errors.append("规则编号 非法（小写字母、数字、-、_，1–64）")
    kind = str(values.get("kind") or "").strip()
    if kind and kind not in RULE_KINDS:
        errors.append("规则类型 只能是 " + " / ".join(RULE_KINDS))
    name = str(values.get("name") or "").strip()
    if len(name) > 64:
        errors.append("规则名称 最长 64 字")
    config_text = str(values.get("config_json") or "").strip()
    if config_text:
        try:
            config = json.loads(config_text)
        except ValueError:
            errors.append("规则配置 JSON 不是合法 JSON")
        else:
            if not isinstance(config, dict):
                errors.append("规则配置 JSON 必须是对象")
    for recipient in [item.strip() for item in str(values.get("recipients") or "").split(",") if item.strip()]:
        if not EMAIL_RE.match(recipient):
            errors.append("收件人邮箱 格式不正确：" + recipient)
    valid_roles = {"platform_admin", "ops", "cost_admin", "internal_readonly"}
    for role in [item.strip() for item in str(values.get("subscriber_roles") or "").split(",") if item.strip()]:
        if role not in valid_roles:
            errors.append("订阅角色非法：" + role)


def _validate_alert_silence_add(values: dict, errors: list[str]) -> None:
    reason = str(values.get("reason") or "").strip()
    if len(reason) > 500:
        errors.append("静默理由 最长 500 字")
    hours_text = str(values.get("hours") or "").strip()
    if hours_text:
        try:
            hours = float(hours_text)
        except ValueError:
            errors.append("持续小时数 要是数字")
        else:
            if hours <= 0 or hours > 8760:
                errors.append("持续小时数 要在 0 到 8760 之间")
    for kind in [item.strip() for item in str(values.get("kinds") or "").split(",") if item.strip()]:
        if kind not in RULE_KINDS:
            errors.append("静默类型非法：" + kind)


def _validate_alert_silence_end(values: dict, errors: list[str]) -> None:
    silence_id = str(values.get("silence_id") or "").strip()
    if silence_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", silence_id):
        errors.append("静默窗口编号 非法")


def _validate_alert_event_ack(values: dict, errors: list[str]) -> None:
    event_id = str(values.get("event_id") or "").strip()
    if event_id and not re.fullmatch(r"[1-9][0-9]{0,11}", event_id):
        errors.append("告警事件编号 必须是正整数")


def _validate_cost_allocation_run(values: dict, errors: list[str]) -> None:
    period = str(values.get("period") or "").strip()
    if period and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        errors.append("账期 格式应为 YYYY-MM（例如 2026-12）")


def _validate_model_sync(values: dict, errors: list[str]) -> None:
    provider_id = str(values.get("provider_id") or "").strip()
    if provider_id and not re.fullmatch(r"[a-z0-9_-]{1,64}", provider_id):
        errors.append("接入方编号 非法")


def _validate_key_set_allowed_models(values: dict, errors: list[str]) -> None:
    raw = str(values.get("allowed_models") or "")
    parts = [item.strip() for item in raw.replace("，", ",").split(",") if item.strip()]
    if len(parts) > 64:
        errors.append("可用模型 最多 64 个")
    for item in parts:
        if len(item) > 64 or any(ch.isspace() for ch in item):
            errors.append("可用模型名称非法：" + item)


KIND_VALIDATORS = {
    'quota_upsert': _validate_quota_upsert,
    'quota_remove': _validate_quota_remove,
    'model_group_upsert': _validate_model_group_upsert,
    'key_set_allowed_models': _validate_key_set_allowed_models,
    'billing_plan_publish': _validate_billing_plan_publish,
    'credit_pack_publish': _validate_credit_pack_publish,
    'dictionary_disable': _validate_dictionary,
    'dictionary_upsert': _validate_dictionary,
    'key_create': _validate_key_create,
    'key_rotate': _validate_key_rotate,
    'org_upsert': _validate_org_upsert,
    'price_publish': _validate_price_publish,
    'model_alias_upsert': _validate_model_alias_upsert,
    'endpoint_price_binding_upsert': _validate_endpoint_price_binding_upsert,
    'endpoint_price_binding_remove': _validate_endpoint_price_binding_remove,
    'price_rule_publish': _validate_price_rule_publish,
    'provider_fee_publish': _validate_provider_fee_publish,
    'setting_upsert': _validate_setting_upsert,
    'subscription_binding_remove': _validate_subscription_binding,
    'subscription_binding_upsert': _validate_subscription_binding,
    'subscription_cost_record': _validate_subscription_cost_record,
    'subscription_create': _validate_subscription_create,
    'tracking_proposal_ignore': _validate_tracking_proposal,
    'tracking_proposal_reject': _validate_tracking_proposal,
    'tracking_run': _validate_tracking_run,
    'key_set_expiry': _validate_key_set_expiry,
    'alert_channel_upsert': _validate_alert_channel,
    'alert_rule_upsert': _validate_alert_rule,
    'alert_silence_add': _validate_alert_silence_add,
    'alert_silence_end': _validate_alert_silence_end,
    'alert_event_ack': _validate_alert_event_ack,
    'cost_allocation_run': _validate_cost_allocation_run,
    'model_sync': _validate_model_sync,
}

_PARTIAL_HANDLERS = frozenset({"key_rotate", "billing_plan_publish", "credit_pack_publish", "key_create", "alert_channel_upsert"})


def validate_values(kind: str, values: dict, write_kinds: dict, *, partial: bool = False) -> list[str]:
    """按表单规格校验值。partial=True 用于 propose 出表单阶段：跳过必填，只校验已填值的格式与语义。"""
    meta = write_kinds.get(kind)
    if meta is None:
        return ["没有这种写操作：" + str(kind)]
    errors = _field_errors(meta, values, partial=partial)
    handler = KIND_VALIDATORS.get(kind)
    if handler is not None:
        if partial and kind in _PARTIAL_HANDLERS:
            handler(values, errors, partial=True)
        else:
            handler(values, errors)
    return errors
