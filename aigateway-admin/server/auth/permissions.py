"""管理面权限管理（V1.0）：角色动作矩阵、授权判定、路由分类与角色存储。

矩阵的唯一真值来源是本文件的 MATRIX_ZH / ACTION_ROWS（运行代码只读这里）；
tests/backend/test_permissions.py 用不变量与逐格规则测试守住它，不依赖任何外部文档。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# ── 角色与动作（矩阵唯一真值来源）────────────────────────────────────────

ROLES_ZH: dict[str, str] = {
    "platform_admin": "平台超管",
    "ops": "运维",
    "cost_admin": "成本管理员",
    "internal_readonly": "内部只读",
    "internal_member": "内部成员",
    "org_admin": "组织管理员",
    "org_member": "组织成员",
    "machine": "机器账号",
}
ROLES: tuple[str, ...] = tuple(ROLES_ZH.keys())

# V1.0 允许分配给内部账号的固定角色（组织角色等 V1.2 绑定表落地后再开放）
INTERNAL_ROLES: tuple[str, ...] = (
    "platform_admin", "ops", "cost_admin", "internal_readonly",
)

# (动作编号, 类别, 动作说明)；全部 35 条均为动作（不入矩阵的说明条目在下方单独维护）
ACTION_ROWS: list[tuple[str, str, str]] = [
    ("system.read", "只读", "看健康、版本、配置项、库结构、快照 / 待重载、路由表、熔断、接入方模板、迁移状态、事件通道健康、容量与性能"),
    ("identity.read", "只读", "看组织、用户、团队、项目、Agent、归属字典、成本中心、组织联系人"),
    ("config.read", "只读", "看接入方、接入点、模型组选路顺序；不含对外发布的模型目录"),
    ("catalog.read", "只读", "看对外发布的模型目录、上下文长度与对外单价"),
    ("key.read", "只读", "看虚拟密钥列表（脱敏）、密钥使用画像"),
    ("usage.summary.read", "只读", "看用量与成本汇总、预算执行、未计价汇总、配额余量、结算单 / 账期、服务可用率"),
    ("usage.events.read", "只读", "看用量事件明细 / 访问审计"),
    ("audit.read", "只读", "看变更记录 / 管理操作审计、被拒记录、异常行为、门户访问、权限变更、变更日历"),
    ("account.read", "只读", "看账号、绑定关系、机器令牌列表（掩码）与权限对照表"),
    ("config.write", "写", "维护接入方、接入点、上游密钥、模型组排序与优先级、启停、导入导出接入配置、门户公告、对话技能库"),
    ("identity.write", "写", "维护组织、Agent、归属字典、成本中心、组织联系人、归属推断规则、停用与导入"),
    ("key.write", "写", "签发、吊销、轮换虚拟密钥、绑定默认归属、限制来源地址、限制密钥可用模型"),
    ("model_catalog.write", "写", "维护模型组属性、对外发布矩阵、模型别名、模型上下线与弃用；不含限制密钥可用模型"),
    ("reload.run", "写", "执行重载"),
    ("probe.run", "写", "连通性测试、拉取上游模型清单与同步、执行系统自检"),
    ("price.write", "写", "维护价格表、规则集、平台费、积分包、订阅套餐与账单、接入点绑价、时区与账期切分"),
    ("quota.write", "写", "配置配额与限流、软硬限、速率限制、设置密钥额度、记录配额变更"),
    ("quota.request", "写", "提交额度申请（审批与落地仍走 quota.write）"),
    ("alert.write", "写", "配置配额 / 成本 / 故障 / 凭证到期告警、通知渠道、订阅与静默、成本异常检测"),
    ("ops.run", "写", "数据库备份与恢复、执行迁移与升级、设置事件与审计保留期"),
    ("account.write", "写", "创建 / 停用账号、邀请外部账号、重置密码、踢出他人会话、绑定与解除组织 / 项目"),
    ("machine_token.write", "写", "签发、授权、轮换、吊销机器令牌"),
    ("chat.use", "对话", "使用管理面对话控制台（工具按目标动作与数据范围再判）"),
    ("user.read", "只读", "看内部用户列表与详情（组织/团队成员关系、名下密钥）"),
    ("user.write", "写", "维护内部用户（新建、修改、停用、启用）"),
    ("team.read", "只读", "看团队列表与详情（成员、项目、团队密钥）"),
    ("team.write", "写", "维护团队与团队成员（新建、修改、启停、成员角色）"),
    ("project.read", "只读", "看项目列表与详情（所属团队、项目下密钥）"),
    ("project.write", "写", "维护项目（新建、修改、停用）"),
    ("onboarding.read", "只读", "看平台入驻邮件配置与模板、默认开通策略、投递记录、待重试投递、单点登录提供商与外部身份绑定（不含凭据）"),
    ("onboarding.write", "写", "维护平台入驻邮件配置、模板、自助注册与默认开通策略"),
    ("org.invite", "写", "创建、重发与撤销组织邀请"),
    ("team.invite", "写", "创建、重发与撤销团队邀请（同时要求团队管理员范围）"),
    ("sso.write", "写", "配置企业单点登录提供商、域名白名单与默认开通复用"),
    ("provider_balance.read", "只读", "查询上游接入方余额、套餐额度与历史趋势"),
]
ACTIONS: tuple[str, ...] = tuple(row[0] for row in ACTION_ROWS)
ACTION_META: dict[str, dict[str, str]] = {
    aid: {"category": cat, "label": label} for aid, cat, label in ACTION_ROWS
}

MATRIX_ZH: dict[str, dict[str, str]] = {
    "system.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "identity.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "config.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "catalog.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "key.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "usage.summary.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "usage.events.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "禁止", "internal_readonly": "允许", "internal_member": "禁止", "org_admin": "仅绑定范围", "org_member": "禁止", "machine": "按令牌授权"},
    "audit.read": {"platform_admin": "允许", "ops": "配置类", "cost_admin": "价格与配额类", "internal_readonly": "允许", "internal_member": "禁止", "org_admin": "本组织相关", "org_member": "禁止", "machine": "按令牌授权"},
    "account.read": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "永不授予"},
    "config.write": {"platform_admin": "允许", "ops": "允许", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "identity.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "key.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "model_catalog.write": {"platform_admin": "允许", "ops": "允许", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "reload.run": {"platform_admin": "允许", "ops": "允许", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "probe.run": {"platform_admin": "允许", "ops": "允许", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "price.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "允许", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "quota.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "允许", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "quota.request": {"platform_admin": "禁止", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "仅绑定范围", "org_member": "禁止", "machine": "禁止"},
    "alert.write": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "ops.run": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "永不授予"},
    "account.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "永不授予"},
    "machine_token.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "永不授予"},
    "chat.use": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "禁止"},
    "user.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "user.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
    "team.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "team.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "project.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "project.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "按令牌授权"},
    "onboarding.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "永不授予"},
    "onboarding.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "永不授予"},
    "org.invite": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "仅绑定范围", "org_member": "禁止", "machine": "永不授予"},
    "team.invite": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "仅绑定范围", "org_admin": "仅绑定范围", "org_member": "仅绑定范围", "machine": "永不授予"},
    "sso.write": {"platform_admin": "允许", "ops": "禁止", "cost_admin": "禁止", "internal_readonly": "禁止", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "永不授予"},
    "provider_balance.read": {"platform_admin": "允许", "ops": "允许", "cost_admin": "允许", "internal_readonly": "允许", "internal_member": "禁止", "org_admin": "禁止", "org_member": "禁止", "machine": "按令牌授权"},
}

# 中文规则与内部判定含义
ALLOWED_TENANT = "allowed"
DENIED = "denied"
BOUND_ONLY = "bound_only"
AUDIT_CONFIG = "audit_config"
AUDIT_PRICE_QUOTA = "audit_price_quota"
MACHINE_TOKEN = "machine_token"
NEVER = "never"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    scope: str | None = None
    reason: str = "ok"
    rule: str = ""
    audit_filter: str | None = None  # "config" / "price_quota"；None=完整审计


def evaluate(role: str | None, action: str, *, bound: bool = False) -> Decision:
    """按矩阵规则判定；未知角色 / 动作 / 规则一律拒绝（默认拒绝）。"""
    if not role or role not in ROLES:
        return Decision(False, reason="no_role")
    if action not in MATRIX_ZH:
        return Decision(False, reason="unknown_action")
    rule = MATRIX_ZH[action].get(role, "")
    if rule == "允许":
        return Decision(True, scope="tenant", rule=rule)
    if rule in ("仅绑定范围", "本组织相关"):
        if bound:
            return Decision(True, scope="org", rule=rule)
        return Decision(False, reason="no_binding", rule=rule)
    if rule == "配置类":
        return Decision(True, scope="tenant", rule=rule, audit_filter="config")
    if rule == "价格与配额类":
        return Decision(True, scope="tenant", rule=rule, audit_filter="price_quota")
    if rule == "按令牌授权":
        return Decision(False, reason="machine_token_disabled", rule=rule)
    return Decision(False, reason="forbidden", rule=rule)


def allowed_actions(role: str | None) -> list[str]:
    return [action for action in ACTIONS if evaluate(role, action).allowed]


def audit_filter_for(role: str | None) -> str | None | bool:
    """返回 None=完整审计；'config'/'price_quota'=部分审计；False=无审计权限。"""
    decision = evaluate(role, "audit.read")
    if not decision.allowed:
        return False
    return decision.audit_filter


# ── 写操作（变更文档 ops）→ 动作 ─────────────────────────────────────────

OP_PREFIX_ACTIONS: tuple[tuple[str, str], ...] = (
    ("provider.", "config.write"),
    ("endpoint.", "config.write"),
    ("setting.", "config.write"),
    ("mcp_credential.", "config.write"),
    ("org.", "identity.write"),
    ("agent.", "identity.write"),
    ("user.", "user.write"),
    ("team.", "team.write"),
    ("project.", "project.write"),
    ("dictionary.", "identity.write"),
    ("key.", "key.write"),
    ("price.", "price.write"),
    ("price_rule.", "price.write"),
    ("provider_fee.", "price.write"),
    ("credit_pack.", "price.write"),
    ("credit_ledger.", "price.write"),
    ("billing_plan.", "price.write"),
    ("billing_plan_holding.", "price.write"),
    ("model_alias.", "model_catalog.write"),
    ("endpoint_price_binding.", "price.write"),
    ("subscription_cost.", "price.write"),
    ("subscription_binding.", "config.write"),
    ("quota.", "quota.write"),
    ("model_group.", "model_catalog.write"),
    ("alert.", "alert.write"),
)

# 个别操作不按前缀归动作（M4.7：限制密钥可用模型按 key.write 管理，与密钥签发同权）
OP_EXACT_ACTIONS: dict[str, str] = {
    "key.set_allowed_models": "key.write",
    # 组织成员关系由组织管理员（绑定范围）维护；对应 team.write 的「仅绑定范围」。
    "org.member.upsert": "team.write",
    "org.member.remove": "team.write",
}


def action_for_op(op: str) -> str | None:
    name = str(op or "")
    if name in OP_EXACT_ACTIONS:
        return OP_EXACT_ACTIONS[name]
    for prefix, action in OP_PREFIX_ACTIONS:
        if name.startswith(prefix):
            return action
    return None


def actions_for_ops(ops: Iterable[Any]) -> list[str] | None:
    """返回整份变更文档所需动作；任意一项不登记动作返回 None（默认拒绝）。"""
    needed: list[str] = []
    for item in ops:
        if not isinstance(item, dict):
            return None
        action = action_for_op(str(item.get("op") or ""))
        if action is None:
            return None
        if action not in needed:
            needed.append(action)
    return needed


# ── 对话工具 → 动作 ───────────────────────────────────────────────────────

READ_TOOL_ACTIONS: dict[str, str] = {
    "gateway_status": "system.read",
    "runtime_config": "system.read",
    "schema_status": "system.read",
    "list_organizations": "identity.read",
    "organization_detail": "identity.read",
    "list_users": "user.read",
    "list_teams": "team.read",
    "team_detail": "team.read",
    "list_projects": "project.read",
    "list_agents": "identity.read",
    "list_dictionary": "identity.read",
    "list_prices": "config.read",
    "list_model_aliases": "config.read",
    "list_endpoint_price_bindings": "config.read",
    "list_price_rules": "config.read",
    "list_official_price_drafts": "config.read",
    "list_provider_fees": "config.read",
    "list_credit_packs": "config.read",
    "list_billing_plans": "config.read",
    "list_subscription_templates": "config.read",
    "list_subscriptions": "config.read",
    "list_subscription_costs": "usage.summary.read",
    "list_change_proposals": "config.read",
    "tracking_status": "config.read",
    "list_tracking_sources": "config.read",
    "list_tracking_runs": "config.read",
    "list_provider_balances": "provider_balance.read",
    "query_provider_balance": "provider_balance.read",
    "query_provider_balances": "provider_balance.read",
    "list_provider_balance_history": "provider_balance.read",
    "list_quotas": "usage.summary.read",
    "list_model_groups": "config.read",
    "mcp_governance": "config.read",
    "routing_policy": "config.read",
    "list_alerts": "config.read",
    "list_providers": "config.read",
    "list_endpoints": "config.read",
    "routes_for_model": "config.read",
    "preview_route": "config.read",
    "list_keys": "key.read",
    "usage_summary": "usage.summary.read",
    "usage_unpriced": "usage.summary.read",
    "usage_events": "usage.events.read",
    "list_changes": "audit.read",
    "probe_endpoint": "probe.run",
    "provider_model_diff": "probe.run",
    "list_circuits": "system.read",
    "list_backups": "system.read",
    "usage_timezone_status": "system.read",
    "usage_health": "system.read",
    "list_accounts": "account.read",
    "list_permission_matrix": "account.read",
    "list_auth_events": "audit.read",
    "onboarding_mail_settings": "onboarding.read",
    "list_onboarding_templates": "onboarding.read",
    "onboarding_policy": "onboarding.read",
    "list_onboarding_deliveries": "onboarding.read",
    "list_sso_providers": "onboarding.read",
    "list_sso_identities": "onboarding.read",
    "list_catalog_models": "catalog.read",
    "list_denied_requests": "audit.read",
}
WRITE_KIND_ACTIONS: dict[str, str] = {
    "org_upsert": "identity.write",
    "org_disable": "identity.write",
    "dictionary_upsert": "identity.write",
    "dictionary_disable": "identity.write",
    "provider_upsert": "config.write",
    "provider_set_secret": "config.write",
    "provider_disable": "config.write",
    "endpoint_upsert": "config.write",
    "endpoint_disable": "config.write",
    "key_create": "key.write",
    "key_revoke": "key.write",
    "key_rotate": "key.write",
    "reload": "reload.run",
    "setting_upsert": "config.write",
    "routing_policy_update": "config.write",
    "mcp_policy_update": "config.write",
    "mcp_credential_set": "config.write",
    "mcp_credential_remove": "config.write",
    "price_publish": "price.write",
    "model_alias_upsert": "model_catalog.write",
    "endpoint_price_binding_upsert": "price.write",
    "endpoint_price_binding_remove": "price.write",
    "price_rule_publish": "price.write",
    "provider_fee_publish": "price.write",
    "credit_pack_publish": "price.write",
    "billing_plan_publish": "price.write",
    "subscription_create": "price.write",
    "subscription_binding_upsert": "config.write",
    "subscription_binding_remove": "config.write",
    "subscription_cost_record": "price.write",
    "account_create": "account.write",
    "account_disable": "account.write",
    "account_enable": "account.write",
    "account_role": "account.write",
    "account_invite": "account.write",
    "account_reset_password": "account.write",
    "backup": "ops.run",
    "tracking_proposal_ignore": "config.write",
    "tracking_proposal_reject": "config.write",
    "tracking_run": "config.write",
    "quota_upsert": "quota.write",
    "quota_remove": "quota.write",
    "model_group_upsert": "model_catalog.write",
    "key_set_allowed_models": "key.write",
    "user_upsert": "user.write",
    "user_disable": "user.write",
    "user_enable": "user.write",
    "user_delete": "user.write",
    "org_delete": "identity.write",
    "org_member_upsert": "team.write",
    "org_member_remove": "team.write",
    "team_upsert": "team.write",
    "team_disable": "team.write",
    "team_enable": "team.write",
    "team_delete": "team.write",
    "team_member_upsert": "team.write",
    "team_member_remove": "team.write",
    "project_upsert": "project.write",
    "project_disable": "project.write",
    "project_delete": "project.write",
    "agent_upsert": "identity.write",
    "agent_disable": "identity.write",
    "agent_enable": "identity.write",
    "key_set_note": "key.write",
    "key_set_alias": "key.write",
    "key_block": "key.write",
    "key_unblock": "key.write",
    "key_delete": "key.write",
    "key_set_expiry": "key.write",
    "subscription_lifecycle_run": "price.write",
    "cost_allocation_run": "price.write",
    "model_sync": "probe.run",
    "usage_rebuild": "config.write",
    "alert_channel_upsert": "alert.write",
    "alert_rule_upsert": "alert.write",
    "alert_silence_add": "alert.write",
    "alert_silence_end": "alert.write",
    "alert_event_ack": "alert.write",
    "alert_evaluate": "alert.write",
}

# 个别写表单需要同时具备多个动作（按全部满足才开放工具与执行）：
WRITE_KIND_EXTRA_ACTIONS: dict[str, tuple[str, ...]] = {
    "subscription_lifecycle_run": ("config.write", "reload.run"),
}


def tool_action(tool_name: str) -> str | None:
    name = str(tool_name or "")
    if name in READ_TOOL_ACTIONS:
        return READ_TOOL_ACTIONS[name]
    if name.startswith("propose_"):
        return WRITE_KIND_ACTIONS.get(name[len("propose_"):])
    return None


# ── 路由分类（覆盖测试会遍历 FastAPI routes 逐条核对）────────────────────

PUBLIC = "@public"
SELF = "@self"
DYNAMIC = "@dynamic"

_PUBLIC_ROUTES = (
    ("POST", r"^/api/auth/login$"),
    ("GET", r"^/api/auth/register/info$"),
    ("POST", r"^/api/auth/register$"),
    ("POST", r"^/api/auth/register/verify/info$"),
    ("POST", r"^/api/auth/register/verify/accept$"),
    ("POST", r"^/api/auth/invite/info$"),
    ("POST", r"^/api/auth/invite/accept$"),
    ("POST", r"^/api/auth/forgot-password$"),
    ("POST", r"^/api/auth/reset-password/info$"),
    ("POST", r"^/api/auth/reset-password/accept$"),
    ("GET", r"^/api/auth/sso/providers$"),
    ("GET", r"^/api/auth/sso/[^/]+/start$"),
    ("GET", r"^/api/auth/sso/[^/]+/callback$"),
    ("POST", r"^/api/auth/sso/email/info$"),
    ("POST", r"^/api/auth/sso/email/start$"),
    ("POST", r"^/api/auth/sso/email/verify$"),
    ("GET", r"^/api/health$"),
)
_SELF_ROUTES = (
    ("POST", r"^/api/auth/logout$"),
    ("GET", r"^/api/auth/session$"),
    ("POST", r"^/api/auth/password/change$"),
    ("POST", r"^/api/auth/reauth$"),
    ("GET", r"^/api/auth/sessions$"),
    ("POST", r"^/api/auth/sessions/revoke-others$"),
    ("DELETE", r"^/api/auth/sessions/[^/]+$"),
    ("GET", r"^/api/auth/sso/identities$"),
    ("POST", r"^/api/auth/sso/bind/[^/]+/start$"),
    ("DELETE", r"^/api/auth/sso/identities/[^/]+$"),
)
_DYNAMIC_ROUTES = (
    ("POST", r"^/api/change/plan$"),
    ("POST", r"^/api/change/apply$"),
    ("POST", r"^/api/confirm/preview$"),
    ("PATCH", r"^/api/tracking/proposals/[^/]+$"),
    ("POST", r"^/api/tracking/proposals/[^/]+/(ignore|reject)$"),
    ("GET", r"^/api/forms/[^/]+$"),
    ("POST", r"^/api/forms/validate$"),
)
_ACTION_ROUTES = (
    ("GET", r"^/api/auth/accounts$", "account.read"),
    ("POST", r"^/api/auth/accounts$", "account.write"),
    ("GET", r"^/api/auth/accounts/[^/]+$", "account.read"),
    ("POST", r"^/api/auth/accounts/[^/]+/sessions/revoke-all$", "account.write"),
    ("DELETE", r"^/api/auth/accounts/[^/]+/sessions/[^/]+$", "account.write"),
    ("POST", r"^/api/auth/accounts/[^/]+/(disable|enable|invite|reset-password|role|reset-link)$", "account.write"),
    ("PUT", r"^/api/auth/accounts/[^/]+/email$", "account.write"),
    ("GET", r"^/api/auth/accounts/[^/]+/invitations$", "account.read"),
    ("POST", r"^/api/auth/accounts/[^/]+/invitations/[^/]+/revoke$", "account.write"),
    ("GET", r"^/api/auth/accounts/[^/]+/identities$", "account.read"),
    ("DELETE", r"^/api/auth/accounts/[^/]+/identities/[^/]+$", "sso.write"),
    ("GET", r"^/api/onboarding/mail$", "onboarding.read"),
    ("PUT", r"^/api/onboarding/mail$", "onboarding.write"),
    ("POST", r"^/api/onboarding/mail/test$", "onboarding.write"),
    ("GET", r"^/api/onboarding/mail/templates$", "onboarding.read"),
    ("PUT", r"^/api/onboarding/mail/templates/[^/]+$", "onboarding.write"),
    ("POST", r"^/api/onboarding/mail/templates/[^/]+/(preview|reset|test)$", "onboarding.write"),
    ("GET", r"^/api/onboarding/policy$", "onboarding.read"),
    ("PUT", r"^/api/onboarding/policy$", "onboarding.write"),
    ("GET", r"^/api/onboarding/deliveries$", "onboarding.read"),
    ("POST", r"^/api/onboarding/deliveries/[^/]+/retry$", "onboarding.write"),
    ("POST", r"^/api/onboarding/jobs/[^/]+/retry$", "onboarding.write"),
    ("GET", r"^/api/model-groups$", "config.read"),
    ("GET", r"^/api/catalog/models$", "catalog.read"),
    ("GET", r"^/api/catalog/models/[^/]+$", "catalog.read"),
    ("GET", r"^/api/quotas$", "usage.summary.read"),
    ("POST", r"^/api/quotas/sync-spend$", "quota.write"),
    ("GET", r"^/api/routing-policy$", "config.read"),
    ("GET", r"^/api/mcp-policy$", "config.read"),
    ("POST", r"^/api/routes/preview$", "config.read"),
    ("GET", r"^/api/denied-requests$", "audit.read"),
    ("GET", r"^/api/alerts$", "config.read"),
    ("POST", r"^/api/alerts/(channels|rules|silences|evaluate)$", "alert.write"),
    ("POST", r"^/api/alerts/silences/[^/]+/end$", "alert.write"),
    ("POST", r"^/api/alerts/events/[^/]+/ack$", "alert.write"),
    ("GET", r"^/api/auth/permissions$", "account.read"),
    ("GET", r"^/api/auth/events$", "audit.read"),
    ("GET", r"^/api/changes$", "audit.read"),
    ("GET", r"^/api/gateway/(status|version|schema|config|circuits)$", "system.read"),
    ("GET", r"^/api/presets$", "system.read"),
    ("GET", r"^/api/system/config$", "system.read"),
    ("GET", r"^/api/system/usage-timezone$", "system.read"),
    ("GET", r"^/api/system/usage-health$", "system.read"),
    ("GET", r"^/api/system/backups$", "system.read"),
    ("POST", r"^/api/system/backups$", "ops.run"),
    ("POST", r"^/api/system/usage-rebuild$", "config.write"),
    ("GET", r"^/api/gateway/routes$", "config.read"),
    ("POST", r"^/api/gateway/reload$", "reload.run"),
    ("GET", r"^/api/endpoints$", "config.read"),
    ("GET", r"^/api/playground/models$", "key.read"),
    ("POST", r"^/api/playground/preflight$", "key.read"),
    ("POST", r"^/api/endpoints/[^/]+/probe$", "probe.run"),
    ("POST", r"^/api/provider-models$", "probe.run"),
    ("POST", r"^/api/providers/[^/]+/model-sync$", "probe.run"),
    ("POST", r"^/api/providers/[^/]+/balance$", "provider_balance.read"),
    ("POST", r"^/api/providers/balances/query$", "provider_balance.read"),
    ("GET", r"^/api/providers/[^/]+/balance/history$", "provider_balance.read"),
    ("GET", r"^/api/providers/balances/latest$", "provider_balance.read"),
    ("GET", r"^/api/providers$", "config.read"),
    ("GET", r"^/api/prices$", "config.read"),
    ("GET", r"^/api/pricing/aliases$", "config.read"),
    ("GET", r"^/api/pricing/endpoint-bindings$", "config.read"),
    ("GET", r"^/api/pricing/official-drafts$", "config.read"),
    ("GET", r"^/api/pricing/fees$", "config.read"),
    ("GET", r"^/api/pricing/fees/[^/]+/versions$", "config.read"),
    ("GET", r"^/api/pricing/fees/[^/]+$", "config.read"),
    ("GET", r"^/api/pricing/credit-packs$", "config.read"),
    ("GET", r"^/api/pricing/credit-packs/[^/]+/versions$", "config.read"),
    ("GET", r"^/api/pricing/credit-packs/[^/]+$", "config.read"),
    ("GET", r"^/api/pricing/ledger$", "config.read"),
    ("GET", r"^/api/pricing/plans$", "config.read"),
    ("GET", r"^/api/pricing/plans/[^/]+/versions$", "config.read"),
    ("GET", r"^/api/pricing/plans/[^/]+$", "config.read"),
    ("GET", r"^/api/pricing/holdings$", "config.read"),
    ("GET", r"^/api/pricing/holdings/[^/]+$", "config.read"),
    ("GET", r"^/api/pricing/rules$", "config.read"),
    ("GET", r"^/api/pricing/rules/[^/]+/versions$", "config.read"),
    ("GET", r"^/api/pricing/rules/[^/]+$", "config.read"),
    ("POST", r"^/api/pricing/simulate$", "config.read"),
    ("GET", r"^/api/pricing/subscription-templates$", "config.read"),
    ("POST", r"^/api/subscriptions/verify-key$", "price.write"),
    ("POST", r"^/api/subscriptions/lifecycle/run$", "price.write"),
    ("GET", r"^/api/subscriptions$", "config.read"),
    ("GET", r"^/api/subscriptions/[^/]+$", "config.read"),
    ("GET", r"^/api/costs/periods$", "usage.summary.read"),
    ("GET", r"^/api/costs/subscription-bills$", "usage.summary.read"),
    ("GET", r"^/api/costs/allocation$", "usage.summary.read"),
    ("POST", r"^/api/costs/allocation/run$", "price.write"),
    ("GET", r"^/api/tracking/overview$", "config.read"),
    ("GET", r"^/api/tracking/providers$", "config.read"),
    ("PUT", r"^/api/tracking/providers/[^/]+/sources/[^/]+$", "config.write"),
    ("POST", r"^/api/tracking/providers/[^/]+/sources$", "config.write"),
    ("PUT", r"^/api/tracking/providers/[^/]+$", "config.write"),
    ("GET", r"^/api/tracking/runs$", "config.read"),
    ("POST", r"^/api/tracking/run$", "config.write"),
    ("POST", r"^/api/tracking/providers/[^/]+/sources/[^/]+/retry$", "config.write"),
    ("GET", r"^/api/tracking/proposals/[^/]+$", "config.read"),
    ("GET", r"^/api/tracking/proposals$", "config.read"),
    ("GET", r"^/api/keys$", "key.read"),
    ("GET", r"^/api/keys/[^/]+$", "key.read"),
    ("GET", r"^/api/users$", "user.read"),
    ("GET", r"^/api/users/[^/]+$", "user.read"),
    ("GET", r"^/api/teams$", "team.read"),
    ("GET", r"^/api/teams/[^/]+$", "team.read"),
    ("GET", r"^/api/teams/[^/]+/invitations$", "team.invite"),
    ("POST", r"^/api/teams/[^/]+/invitations$", "team.invite"),
    ("POST", r"^/api/teams/[^/]+/invitations/[^/]+/(resend|revoke|retry)$", "team.invite"),
    ("GET", r"^/api/projects$", "project.read"),
    ("GET", r"^/api/projects/[^/]+$", "project.read"),
    ("GET", r"^/api/organizations$", "identity.read"),
    ("GET", r"^/api/organizations/[^/]+$", "identity.read"),
    ("GET", r"^/api/organizations/[^/]+/invitations$", "org.invite"),
    ("POST", r"^/api/organizations/[^/]+/invitations$", "org.invite"),
    ("POST", r"^/api/organizations/[^/]+/invitations/[^/]+/(resend|revoke|retry)$", "org.invite"),
    ("GET", r"^/api/agents$", "identity.read"),
    ("GET", r"^/api/agents/[^/]+$", "identity.read"),
    ("GET", r"^/api/dictionary$", "identity.read"),
    ("GET", r"^/api/usage/summary$", "usage.summary.read"),
    ("GET", r"^/api/usage/summary/window$", "usage.summary.read"),
    ("GET", r"^/api/usage/aggregate$", "usage.summary.read"),
    ("GET", r"^/api/usage/spend$", "usage.summary.read"),
    ("GET", r"^/api/usage/unpriced$", "usage.summary.read"),
    ("GET", r"^/api/usage/(facets|events)$", "usage.events.read"),
    ("GET", r"^/api/usage/events/summary$", "usage.events.read"),
    ("GET", r"^/api/usage/events/by-request/[^/]+$", "usage.events.read"),
    ("GET", r"^/api/chat/info$", "chat.use"),
    ("GET", r"^/api/chat/conversation/[^/]+$", "chat.use"),
    ("GET", r"^/api/chat/logs$", "chat.use"),
    ("GET", r"^/api/chat/logs/conversations$", "chat.use"),
    ("GET", r"^/api/chat/logs/export$", "chat.use"),
    ("POST", r"^/api/chat$", "chat.use"),
)


def classify_route(method: str, path: str) -> tuple[str, str | None] | None:
    """返回 (kind, action)：kind=public/self/dynamic/action；未登记返回 None。"""
    verb = method.upper()
    for m, pattern in _PUBLIC_ROUTES:
        if m == verb and re.match(pattern, path):
            return ("public", None)
    for m, pattern in _SELF_ROUTES:
        if m == verb and re.match(pattern, path):
            return ("self", None)
    for m, pattern in _DYNAMIC_ROUTES:
        if m == verb and re.match(pattern, path):
            return ("dynamic", None)
    for m, pattern, action in _ACTION_ROUTES:
        if m == verb and re.match(pattern, path):
            return ("action", action)
    return None


def matrix_payload() -> dict[str, Any]:
    """给权限对照页 / 接口用的只读矩阵。"""
    return {
        "roles": [{"id": r, "label": ROLES_ZH[r]} for r in ROLES],
        "actions": [
            {"id": aid, "category": ACTION_META[aid]["category"], "label": ACTION_META[aid]["label"],
             "rules": {role: MATRIX_ZH[aid][role] for role in ROLES}}
            for aid in ACTIONS
        ],
    }


# ── 角色存储（ADMIN_DB 的 admin_account_roles；权限主题拥有）──────────────

ROLES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS admin_account_roles (
    account_id TEXT PRIMARY KEY REFERENCES admin_accounts(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    updated_by TEXT,
    updated_at TEXT NOT NULL
);
"""
ROLE_TABLE_COLUMNS = ("account_id", "role", "updated_by", "updated_at")


class PermissionStoreError(Exception):
    """权限表读写失败；调用方按失败关闭处理。"""


def _utc_iso(ts: float | None = None) -> str:
    value = time.time() if ts is None else ts
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PermissionStore:
    """管理库权限侧读写入口；表结构由 auth.py 的 schema v2 维护。"""

    def __init__(self, db_path: str | Path):
        self.path = str(db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def get_role(self, account_id: str) -> str | None:
        try:
            conn = self._connect()
            try:
                row = conn.execute("SELECT role FROM admin_account_roles WHERE account_id=?", (account_id,)).fetchone()
                return str(row["role"]) if row and row["role"] in ROLES else None
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise PermissionStoreError(str(exc))

    def role_map(self) -> dict[str, str]:
        try:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT account_id, role FROM admin_account_roles").fetchall()
                return {str(row["account_id"]): str(row["role"]) for row in rows}
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise PermissionStoreError(str(exc))

    def permissions_for(
        self, account_id: str, *, bound: bool = False, role_override: str | None = None
    ) -> dict[str, Any]:
        """返回 {role, role_label, actions, scope, audit_filter}；失败关闭为无权限。

        bound = 账号有有效组织成员关系；组织角色只有成员关系有效时才拿到「仅绑定范围」的动作。
        role_override = 外部账号由组织成员关系推出的有效组织角色（admin_account_roles 没存）。
        """
        try:
            role = role_override or self.get_role(account_id)
        except PermissionStoreError:
            role = role_override
        if role is None:
            return {"role": None, "role_label": None, "actions": [], "scope": None, "audit_filter": False}
        decisions = {action: evaluate(role, action, bound=bound) for action in ACTIONS}
        actions = [action for action in ACTIONS if decisions[action].allowed]
        if any(d.scope == "tenant" for d in decisions.values() if d.allowed):
            scope = "tenant"
        elif any(d.scope == "org" for d in decisions.values() if d.allowed):
            scope = "org"
        else:
            scope = None
        audit = audit_filter_for(role)
        return {
            "role": role,
            "role_label": ROLES_ZH.get(role, role),
            "actions": actions,
            "scope": scope,
            "audit_filter": audit,
        }

    def set_role(self, account_id: str, role: str, updated_by: str | None = None) -> None:
        if role not in ROLES:
            raise PermissionStoreError("invalid_role")
        try:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO admin_account_roles(account_id, role, updated_by, updated_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET role=excluded.role, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                    (account_id, role, updated_by, _utc_iso()),
                )
                conn.execute("COMMIT")
            except sqlite3.Error:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise PermissionStoreError(str(exc))

    def active_platform_admin_count(self, conn: sqlite3.Connection | None = None) -> int:
        own = conn is None
        try:
            if own:
                conn = self._connect()
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM admin_account_roles r JOIN admin_accounts a ON a.id=r.account_id "
                "WHERE r.role='platform_admin' AND a.status='active'"
            ).fetchone()
            return int(row["n"]) if row else 0
        except sqlite3.Error as exc:
            raise PermissionStoreError(str(exc))
        finally:
            if own and conn is not None:
                conn.close()

    def change_role(
        self, account_id: str, new_role: str, *, actor_id: str, login_name: str | None,
        source_ip: str | None, user_agent: str | None, extra_revoke_reason: str = "role_changed",
    ) -> tuple[str | None, int]:
        """改角色 + 撤销目标全部会话 + 写 role_changed 审计；返回 (before, 撤销会话数)。"""
        if new_role not in ROLES:
            raise PermissionStoreError("invalid_role")
        now = int(time.time())
        try:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT r.role AS role FROM admin_account_roles r WHERE r.account_id=?", (account_id,)
                ).fetchone()
                before = str(row["role"]) if row and row["role"] in ROLES else None
                conn.execute(
                    "INSERT INTO admin_account_roles(account_id, role, updated_by, updated_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET role=excluded.role, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                    (account_id, new_role, actor_id, _utc_iso(now)),
                )
                cur = conn.execute(
                    "UPDATE admin_sessions SET revoked_at=?, revoke_reason=? WHERE account_id=? AND revoked_at IS NULL",
                    (now, extra_revoke_reason, account_id),
                )
                revoked = int(cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0)
                detail = json.dumps({"before": before, "after": new_role}, ensure_ascii=False, sort_keys=True)
                conn.execute(
                    "INSERT INTO admin_auth_events(ts, event, actor_id, target_account_id, login_name, source_ip, user_agent, method, result, detail) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (_utc_iso(now), "role_changed", actor_id, account_id, login_name, source_ip, user_agent, "account_role", "success", detail),
                )
                conn.execute("COMMIT")
                return before, revoked
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise PermissionStoreError(str(exc))


def ensure_role_for_bootstrap(db_path: str | Path, account_id: str) -> None:
    """首个管理员初始化：把该账号设为 platform_admin。"""
    store = PermissionStore(db_path)
    store.set_role(account_id, "platform_admin", updated_by="bootstrap")
