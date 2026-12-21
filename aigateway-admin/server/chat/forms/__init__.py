"""写表单注册表按域拆分（从 chat_write.WRITE_KINDS 拆出，保持原插入顺序）。"""

from __future__ import annotations

from . import account_forms, config_forms, identity_forms, pricing_forms, subscription_forms, v12_forms

WRITE_KIND_ORDER = (
    "org_upsert",
    "org_disable",
    "dictionary_upsert",
    "dictionary_disable",
    "price_publish",
    "provider_upsert",
    "provider_set_secret",
    "provider_disable",
    "endpoint_upsert",
    "endpoint_disable",
    "key_create",
    "key_revoke",
    "key_rotate",
    "reload",
    "setting_upsert",
    "account_create",
    "account_disable",
    "account_enable",
    "account_role",
    "account_invite",
    "account_reset_password",
    "backup",
    "price_rule_publish",
    "provider_fee_publish",
    "billing_plan_publish",
    "subscription_create",
    "subscription_binding_upsert",
    "subscription_binding_remove",
    "subscription_cost_record",
    "cost_adjustment_create",
    "cost_period_lock",
    "cost_recompute_run",
    "settlement_generate",
    "credit_pack_publish",
    "tracking_proposal_ignore",
    "tracking_proposal_reject",
    "quota_upsert",
    "quota_remove",
    "model_group_upsert",
    "key_set_allowed_models",
    "user_upsert",
    "user_disable",
    "user_enable",
    "user_delete",
    "org_delete",
    "org_member_upsert",
    "org_member_remove",
    "team_upsert",
    "team_disable",
    "team_enable",
    "team_delete",
    "team_member_upsert",
    "team_member_remove",
    "project_upsert",
    "project_disable",
    "project_delete",
    "agent_upsert",
    "agent_disable",
    "agent_enable",
    "key_set_note",
    "key_set_alias",
    "key_block",
    "key_unblock",
    "key_delete",
    "model_alias_upsert",
    "endpoint_price_binding_upsert",
    "endpoint_price_binding_remove",
)

_GROUPS = (config_forms, pricing_forms, account_forms, subscription_forms, v12_forms, identity_forms)


def build_chat_forms(prefills: dict) -> dict:
    merged = {}
    for module in _GROUPS:
        merged.update(module.build(prefills))
    return {kind: merged[kind] for kind in WRITE_KIND_ORDER}
