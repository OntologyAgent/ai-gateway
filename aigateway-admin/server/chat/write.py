"""写操作的表单规格、预填与校验（M12.2 WP02 / M12.12-A / M12.12-B）。

每类写操作各一张表单：字段名与 gateway admin apply 的 op 字段同名，前端照着名字拼 ops。
这里只产出「表单规格 + 预填值」，不写库、不预览——落库仍由人点确认后交 Rust 执行。

预填取库现状：upsert 是整行替换（不带 enabled 默认 true 会把停用的对象重新启用），
所以编辑已有对象时表单必须带出整行，不能靠默认值猜。
"""

from __future__ import annotations

import json
import re

from server.auth.permissions import (
    INTERNAL_ROLES,
    ROLES_ZH,
)

# _admin / _ro 保留为模块属性：test_permissions 会 patch chat_write._admin，预填模块经 common 转调这里
from server.core.db import (
    admin_handle as _admin,
    readonly_connect as _ro,
)
from server.core.catalog_schema import (
    ID_RE,
    PRICE_COLUMNS,
    PRICE_CURRENCIES,
)
from server.chat.forms import build_chat_forms as _build_chat_forms
from server.chat.forms.common import (
    ACCOUNT_KIND_TEXT,
    ACCOUNT_ROLE_OPTIONS,
    ACCOUNT_STATUS_TEXT,
    MODALITIES,
    NATIVE_FORMATS,
    ORG_KINDS,
    PRICE_NATIVE_OPTIONS,
    RULE_MODEL_TYPE_LABELS,
    SUBJECT_KINDS,
    _SUBSCRIPTION_SCOPE_KINDS,
    _SUBSCRIPTION_SCOPE_OPTIONS,
    _rule_model_type_options,
    _subscription_template_options,
    _template_catalog,
)

from server.pricing import billing_plans as billing_plans_service
from server.pricing import credit_packs as credit_packs_service
from server.pricing import engine as pricing_engine_service
from server.pricing import fees as pricing_fees_service
from server.subscriptions import cost as subscription_cost_service

from server.chat.prefills.identity_prefills import (
    prefill_agent_disable,
    prefill_agent_enable,
    prefill_agent_upsert,
    prefill_key_block,
    prefill_key_delete,
    prefill_key_set_alias,
    prefill_key_set_expiry,
    prefill_key_set_note,
    prefill_key_unblock,
    prefill_org_delete,
    prefill_org_member_remove,
    prefill_org_member_upsert,
    prefill_project_delete,
    prefill_project_disable,
    prefill_project_upsert,
    prefill_team_delete,
    prefill_team_disable,
    prefill_team_enable,
    prefill_team_member_remove,
    prefill_team_member_upsert,
    prefill_team_upsert,
    prefill_user_delete,
    prefill_user_disable,
    prefill_user_enable,
    prefill_user_upsert,
)
from server.chat.prefills.v12_prefills import (
    prefill_key_set_allowed_models,
    prefill_model_group_upsert,
    prefill_quota_remove,
    prefill_quota_upsert,
)
from server.chat.prefills.config_prefills import (
    DICTIONARY_COLUMNS,
    DICTIONARY_KINDS,
    DICTIONARY_KIND_TEXT,
    _dictionary_row,
    _key_row,
    _key_rotate_row,
    _org_row,
    _past_iso,
    _registry_row,
    derive_credential_ref,
    prefill_dictionary_disable,
    prefill_dictionary_upsert,
    prefill_endpoint_disable,
    prefill_endpoint_upsert,
    prefill_key_create,
    prefill_key_revoke,
    prefill_key_rotate,
    prefill_org_disable,
    prefill_org_upsert,
    prefill_provider_disable,
    prefill_provider_set_secret,
    prefill_provider_upsert,
    prefill_reload,
    prefill_routing_policy_update,
    prefill_mcp_credential_remove,
    prefill_mcp_credential_set,
    prefill_mcp_policy_update,
    prefill_setting_upsert,
    prefill_tracking_run,
    prefill_usage_rebuild,
)
from server.chat.prefills.account_prefills import (
    _account_display,
    _account_row,
    _account_target,
    prefill_account_create,
    prefill_account_disable,
    prefill_account_enable,
    prefill_account_invite,
    prefill_account_reset_password,
    prefill_account_role,
    prefill_backup,
)
from server.chat.prefills.pricing_prefills import (
    _FEE_DEFAULT_CONDITION,
    prefill_endpoint_price_binding_remove,
    prefill_endpoint_price_binding_upsert,
    prefill_model_alias_upsert,
    _FEE_DEFAULT_EFFECT,
    _PACK_DEFAULTS,
    _PLAN_DEFAULTS,
    _draft_prefill,
    _explicit_text,
    _fee_json_text,
    _fee_latest,
    _pack_latest,
    _parse_price_time,
    _plan_latest,
    _price_latest,
    _price_values_from_draft,
    _rule_default_json,
    _rule_json_text,
    _rule_latest,
    _rule_values_from_draft,
    prefill_billing_plan_publish,
    prefill_credit_pack_publish,
    prefill_price_publish,
    prefill_price_rule_publish,
    prefill_provider_fee_publish,
)
from server.chat.prefills.ops_prefills import (
    prefill_alert_channel_upsert,
    prefill_alert_evaluate,
    prefill_alert_event_ack,
    prefill_alert_rule_upsert,
    prefill_alert_silence_add,
    prefill_alert_silence_end,
    prefill_cost_allocation_run,
    prefill_model_sync,
    prefill_subscription_lifecycle_run,
)
from server.chat.prefills.subscription_prefills import (
    _DECIMAL_RE,
    _SUBSCRIPTION_ID_RE,
    _current_period,
    _decimal_to_micros,
    _existing_holding_ids,
    _generate_subscription_id,
    _micros_to_decimal,
    _subscription_row,
    _tracking_proposal_row,
    _valid_date,
    prefill_subscription_binding_remove,
    prefill_subscription_binding_upsert,
    prefill_subscription_cost_record,
    prefill_subscription_create,
    prefill_tracking_proposal_decision,
)
from server.chat.validation import validate_values as _validate_values


def _text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    # 数组字段（模态、思考档位）用逗号分隔，前端也按逗号拆回来
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


_PREFILLS = {name: value for name, value in globals().items() if name.startswith("prefill_") and callable(value)}
WRITE_KINDS: dict[str, dict] = _build_chat_forms(_PREFILLS)


def form_fields(kind: str) -> list[dict]:
    return [dict(field) for field in WRITE_KINDS.get(kind, {}).get("fields", [])]


def form_spec(kind: str, values: dict) -> dict:
    """把预填值塞进字段：表单里的 value 一律是字符串，复选框用 true / false。"""
    fields = form_fields(kind)
    for field in fields:
        name = field["name"]
        if name not in values or values[name] is None:
            continue
        if field.get("type") == "checkbox":
            # 库里存的是 0/1，复选框要说 true / false
            raw = str(values[name]).strip().lower()
            field["value"] = "true" if raw in ("1", "true", "yes") else "false"
        else:
            field["value"] = _text(values[name])
    meta = WRITE_KINDS.get(kind, {})
    return {
        "title": meta.get("title") or kind,
        "description": meta.get("description") or "",
        "action": "plan_" + kind,
        "submitLabel": meta.get("submit_label") or "出变更计划",
        "fields": fields,
    }


def propose(kind: str, args: dict) -> dict:
    """propose_* 的公共实现：预填 + 规格；不写库。"""
    meta = WRITE_KINDS.get(kind)
    if meta is None:
        return {"ok": False, "error": "没有这种写操作：" + str(kind)}
    values, err = meta["prefill"](args or {})
    if err:
        return {"ok": False, "error": err}
    errors = _validate_values(kind, values or {}, WRITE_KINDS, partial=True)
    if errors:
        return {"ok": False, "error": "；".join(errors), "errors": errors}
    form = form_spec(kind, values or {})
    # 不显示在表单里、但 ops 必须带上的字段（轮换还要带旧密钥编号 / 主体 / 原到期）
    shown = {field["name"] for field in form["fields"]}
    hidden = set(meta.get("hidden") or ())
    defaults = {
        name: _text(value)
        for name, value in (values or {}).items()
        if name not in shown and (name == "credential_ref" or name in hidden) and value not in (None, "")
    }
    return {"ok": True, "kind": kind, "op": meta["op"], "prefill": values, "form": form, "defaults": defaults}


def validate_values(kind: str, values: dict) -> list[str]:
    """表单值的服务端校验：必填、枚举、数字。越界的一律报出来，不猜默认值。"""
    return _validate_values(kind, values, WRITE_KINDS)


def declarations() -> list[dict]:
    items = []
    for kind, meta in WRITE_KINDS.items():
        items.append(
            {
                "name": "propose_" + kind,
                "summary": meta["summary"] + "（" + meta["title"] + "）",
                "properties": meta["properties"],
                "required": meta["required"],
                "handler": (lambda args, kind=kind: propose(kind, args)),
                "kind": "write",
            }
        )
    return items


def handlers() -> dict:
    return {item["name"]: item["handler"] for item in declarations()}


def tool_schemas() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": item["name"],
                "description": item["summary"],
                "parameters": {
                    "type": "object",
                    "properties": item["properties"],
                    "required": item["required"],
                },
            },
        }
        for item in declarations()
    ]


def _selftest() -> int:
    failures: list[str] = []

    def check(label, condition):
        if not condition:
            failures.append(label)

    check("写操作无重名", len(WRITE_KINDS) == len(set(WRITE_KINDS)) and len(WRITE_KINDS) > 0)
    check("价格表单字段", [f["name"] for f in form_spec("price_publish", {})["fields"]] == ["id", "provider_id", "model", "native_format", "currency", "input_price_micros", "output_price_micros", "cache_read_price_micros", "cache_write_price_micros", "effective_from", "effective_to", "note"])
    check("价格表单校验", validate_values("price_publish", {"id": "p1", "model": "m", "currency": "USD", "input_price_micros": "-1", "output_price_micros": "abc", "cache_read_price_micros": "1", "effective_from": "2026-01-01T00:00:00Z"}) != [] and validate_values("price_publish", {"id": "p1", "model": "m", "currency": "EUR", "input_price_micros": "1", "output_price_micros": "1", "cache_read_price_micros": "1", "effective_from": "2026-01-01T00:00:00Z"}) != [])
    check("规则表单字段", [f["name"] for f in form_spec("price_rule_publish", {})["fields"]] == ["id", "provider_id", "model", "native_format", "currency", "effective_from", "effective_to", "base_price_id", "pricing_model_type", "rule_json", "note"])
    check("规则表单文本域", any(f["name"] == "rule_json" and f.get("type") == "textarea" for f in form_spec("price_rule_publish", {})["fields"]))
    check("规则表单校验坏 JSON 与非法类型", validate_values("price_rule_publish", {"id": "r1", "model": "m", "pricing_model_type": "rule_set", "rule_json": "{bad", "effective_from": "2026-01-01T00:00:00Z"}) != [] and validate_values("price_rule_publish", {"id": "r1", "model": "m", "pricing_model_type": "bogus", "rule_json": '{"include_base_price": true}', "effective_from": "2026-01-01T00:00:00Z"}) != [])
    check("规则表单接受合法规则", validate_values("price_rule_publish", {"id": "r1", "model": "m", "currency": "USD", "pricing_model_type": "rule_set", "rule_json": '{"include_base_price": true}', "effective_from": "2026-01-01T00:00:00Z"}) == [])
    check("价格与规则表单声明草案编号参数", "draft_id" in WRITE_KINDS["price_publish"]["properties"] and "draft_id" in WRITE_KINDS["price_rule_publish"]["properties"])
    check("草案编号不进表单字段", all(f["name"] != "draft_id" for f in form_spec("price_publish", {})["fields"]) and all(f["name"] != "draft_id" for f in form_spec("price_rule_publish", {})["fields"]))
    check("平台费表单字段", [f["name"] for f in form_spec("provider_fee_publish", {})["fields"]] == ["id", "provider_id", "name", "fee_type", "basis", "currency", "charge_to", "stack_group", "condition_json", "effect_json", "effective_from", "effective_to", "note"])
    check("平台费表单文本域", any(f["name"] == "condition_json" and f.get("type") == "textarea" for f in form_spec("provider_fee_publish", {})["fields"]) and any(f["name"] == "effect_json" and f.get("type") == "textarea" for f in form_spec("provider_fee_publish", {})["fields"]))
    fee_base = {"id": "or-card-fee", "provider_id": "openrouter", "name": "标准卡平台费", "fee_type": "platform_fee", "basis": "topup_amount", "currency": "USD", "charge_to": "on_top", "condition_json": '{"payment_method": "card"}', "effect_json": '{"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"}', "effective_from": "2026-12-01T00:00:00Z"}
    check("订阅套餐表单字段", [f["name"] for f in form_spec("billing_plan_publish", {})["fields"]] == ["id", "provider_id", "product_line", "name", "tier", "currency", "price_json", "quotas_json", "credit_charge_json", "rate_limits_json", "overage_json", "eligibility_json", "effective_from", "effective_to", "note"])
    check("订阅套餐表单文本域", any(f["name"] == "quotas_json" and f.get("type") == "textarea" for f in form_spec("billing_plan_publish", {})["fields"]) and any(f["name"] == "credit_charge_json" and f.get("type") == "textarea" for f in form_spec("billing_plan_publish", {})["fields"]))
    plan_base = {"id": "glm-coding-lite", "provider_id": "zhipu", "product_line": "glm_coding", "name": "GLM Coding Plan Lite", "tier": "lite", "currency": "CNY", "price_json": '{"cycle": "month", "price_micros": 94000000}', "quotas_json": '{"pools": [{"id": "5h", "credits": 2000, "window": "5h"}, {"id": "week", "credits": 10000, "window": "week"}]}', "credit_charge_json": '{"mode": "coefficient", "coefficient_cel": "1.0", "off_peak_percent": "50"}', "rate_limits_json": '{"allowed_models": ["glm-5"], "requests_per_5h": 100}', "overage_json": '{"mode": "wait", "wait_for": "5h"}', "eligibility_json": '{"key_isolation": "shared"}', "effective_from": "2026-12-01T00:00:00Z"}
    check("订阅套餐表单接受合法配置", validate_values("billing_plan_publish", plan_base) == [])
    check("订阅套餐表单校验坏 JSON 与非法配置", validate_values("billing_plan_publish", {**plan_base, "quotas_json": "{bad"}) != [] and validate_values("billing_plan_publish", {**plan_base, "quotas_json": '{"pools": []}'}) != [] and validate_values("billing_plan_publish", {**plan_base, "credit_charge_json": '{"mode": "per_call"}'}) != [] and validate_values("billing_plan_publish", {**plan_base, "overage_json": '{"mode": "bogus"}'}) != [] and validate_values("billing_plan_publish", {**plan_base, "product_line": ""}) != [])
    check("积分包表单字段", [f["name"] for f in form_spec("credit_pack_publish", {})["fields"]] == ["id", "provider_id", "kind", "name", "currency", "price_json", "credits_json", "validity_json", "limits_json", "eligibility_json", "application_json", "refund_json", "effective_from", "effective_to", "note"])
    check("积分包表单文本域", any(f["name"] == "credits_json" and f.get("type") == "textarea" for f in form_spec("credit_pack_publish", {})["fields"]) and any(f["name"] == "validity_json" and f.get("type") == "textarea" for f in form_spec("credit_pack_publish", {})["fields"]))
    pack_base = {"id": "glm-booster-10000", "provider_id": "zhipu", "kind": "pack", "name": "GLM 加油包 10000", "currency": "CNY", "price_json": "{}", "credits_json": '{"mode": "fixed", "credits": 10000}', "validity_json": '{"months": 2}', "limits_json": '{"max_purchases_per_month": 3}', "eligibility_json": '{"usable_only_with_active_plan": true}', "application_json": '{"exempt_overage": true}', "refund_json": '{"refundable": true, "unused_only": true, "before_expiry_only": true}', "effective_from": "2026-12-01T00:00:00Z"}
    check("积分包表单接受合法配置", validate_values("credit_pack_publish", pack_base) == [])
    check("积分包表单校验坏 JSON 与非法面额", validate_values("credit_pack_publish", {**pack_base, "credits_json": "{bad"}) != [] and validate_values("credit_pack_publish", {**pack_base, "credits_json": '{"mode": "fixed"}'}) != [] and validate_values("credit_pack_publish", {**pack_base, "kind": "extra_usage", "credits_json": '{"mode": "fixed", "credits": 1}'}) != [] and validate_values("credit_pack_publish", {**pack_base, "validity_json": "{}"}) != [] and validate_values("credit_pack_publish", {**pack_base, "limits_json": '{"min_amount_micros": 5, "max_amount_micros": 1}'}) != [])
    check("平台费表单接受合法配置", validate_values("provider_fee_publish", fee_base) == [])
    check("平台费表单校验坏 JSON 与非法效果", validate_values("provider_fee_publish", {**fee_base, "condition_json": "{bad"}) != [] and validate_values("provider_fee_publish", {**fee_base, "effect_json": "{}"}) != [] and validate_values("provider_fee_publish", {**fee_base, "effect_json": '{"percentage": "120"}'}) != [] and validate_values("provider_fee_publish", {**fee_base, "fee_type": "bogus"}) != [])
    sub_base = {"template_id": "glm-coding-lite", "term": "month", "subscription_id": "sub-check", "date": "2026-12-17", "account_ref": "", "note": ""}
    check("新建订阅表单字段", [f["name"] for f in form_spec("subscription_create", {})["fields"]] == ["template_id", "term", "subscription_id", "date", "account_ref", "note"])
    check("新建订阅表单校验", validate_values("subscription_create", sub_base) == [] and validate_values("subscription_create", {**sub_base, "template_id": "kimi-code-plus", "term": "quarter"}) != [] and validate_values("subscription_create", {**sub_base, "date": "2026-13-01"}) != [] and validate_values("subscription_create", {**sub_base, "subscription_id": "Bad ID"}) != [])
    check("订阅绑定表单字段", [f["name"] for f in form_spec("subscription_binding_upsert", {})["fields"]] == ["holding_id", "scope_kind", "scope_value"] and [f["name"] for f in form_spec("subscription_binding_remove", {})["fields"]] == ["holding_id", "scope_kind", "scope_value"])
    check("订阅账单表单校验金额", validate_values("subscription_cost_record", {"period": "2026-12", "holding_id": "sub-x", "amount": "12.5"}) == [] and validate_values("subscription_cost_record", {"period": "2026-12", "holding_id": "sub-x", "amount": "-1"}) != [] and validate_values("subscription_cost_record", {"period": "bad", "holding_id": "sub-x", "amount": "1"}) != [])
    check("声明与写操作一一对应", sorted(handlers()) == sorted("propose_" + kind for kind in WRITE_KINDS))
    check("账号创建表单校验必填", validate_values("account_create", {"login_name": "", "kind": "internal"}) != [])
    check("账号角色校验角色枚举", validate_values("account_role", {"id": "u-1", "role": "bogus"}) != [])
    check("账号表单确认按钮文案", form_spec("account_create", {})["submitLabel"] == "下一步：确认创建" and form_spec("backup", {})["submitLabel"] == "下一步：确认备份")
    check("重载表单用确认按钮文案", form_spec("reload", {"scope": "x"})["submitLabel"] == "下一步：确认重载")
    check("归属字典表单校验", validate_values("dictionary_upsert", {"kind": "project", "id": ""}) != [] and validate_values("dictionary_upsert", {"kind": "bogus", "id": "p1"}) != [])
    check("归属字典表单字段", [f["name"] for f in form_spec("dictionary_upsert", {})["fields"]] == ["kind", "id", "name", "enabled"])
    check("组织成本中心字段", any(f["name"] == "cost_center" for f in form_spec("org_upsert", {})["fields"]) and validate_values("org_upsert", {"id": "o", "tenant_id": "t", "kind": "internal", "cost_center": "x" * 65}) != [])
    check("轮换校验宽限期", validate_values("key_rotate", {"grace_hours": "0"}) != [] and validate_values("key_rotate", {"grace_hours": "abc"}) != [])
    check("统计时区校验偏移", validate_values("setting_upsert", {"key": "usage.day_offset", "value": "+99:00"}) != [] and validate_values("setting_upsert", {"key": "usage.day_offset", "value": "+08:00"}) == [])
    check("轮换隐藏字段进 defaults", propose("key_rotate", {"id": "missing"}).get("ok") is False)
    check("表单动作带 kind", form_spec("org_upsert", {})["action"] == "plan_org_upsert")
    check("跟踪运行表单字段", [f["name"] for f in form_spec("tracking_run", {})["fields"]] == ["provider_id", "source_id", "scope"])
    check("跟踪运行表单允许留空全量", form_spec("tracking_run", prefill_tracking_run({})[0])["submitLabel"] == "下一步：确认运行")
    check("跟踪运行校验编号", validate_values("tracking_run", {"provider_id": "deepseek", "source_id": "pricing"}) == [] and validate_values("tracking_run", {"provider_id": "Bad ID"}) != [] and validate_values("tracking_run", {"source_id": "pricing"}) != [])
    check("跟踪运行 propose 返回运行表单", propose("tracking_run", {"provider_id": "deepseek", "source_id": "pricing"}).get("ok") is True)
    check("表单校验拦截非法预填值", propose("tracking_run", {"provider_id": "Bad ID"}).get("ok") is False)
    check("必填校验", any("必填" in item for item in validate_values("org_upsert", {"id": "", "tenant_id": "", "kind": "internal"})))
    check("枚举校验", validate_values("org_upsert", {"id": "o", "tenant_id": "t", "kind": "banana"}) != [])
    check("数字校验", validate_values("endpoint_upsert", {
        "id": "e", "provider_id": "p", "model_name": "m", "native_format": "anthropic_messages",
        "upstream_model": "u", "base_url": "https://x", "model_kind": "chat", "priority": "abc",
    }) != [])
    spec = form_spec("key_create", {"user_id": "u-1", "note": "x"})
    check("预填进字段", any(f["name"] == "user_id" and f.get("value") == "u-1" for f in spec["fields"]))
    check("复选框值是 true/false", form_spec("org_disable", {"id": "o", "enabled": False})["fields"][1].get("value") == "false")
    if failures:
        print("写操作自检未通过：" + "；".join(failures))
        return 1
    print("写操作自检通过")
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_selftest())
