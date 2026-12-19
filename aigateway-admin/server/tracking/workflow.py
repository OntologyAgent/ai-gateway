"""跟踪提案与变更文档的衔接校验（M15 / V1.2 WP5B）。

- 提案按变化类型判权：价格、规则、套餐、积分包与平台费走 price.write；模型与其它走 config.write。
- 确认生效时校验变更文档与提案一致：目标操作、操作类别、接入方与生效开始时间。
- 提案编辑、忽略、驳回与确认状态迁移在 store 中实现，这里只做纯校验与判权映射。
"""

from __future__ import annotations

from typing import Any

from server.auth import permissions as permissions
from server.pricing import service as pricing

PRICE_CHANGE_TYPES = frozenset({"price", "rule", "billing_plan", "credit_pack", "provider_fee"})
PROPOSAL_TARGET_OPS: dict[str, str] = {
    "price": "price.publish",
    "rule": "price_rule.publish",
    "billing_plan": "billing_plan.publish",
    "credit_pack": "credit_pack.publish",
    "provider_fee": "provider_fee.publish",
    "model": "endpoint.upsert",
}


def proposal_action(proposal_or_type: dict[str, Any] | str) -> str:
    """提案操作需要的权限动作：价格类 price.write，其余 config.write。"""
    if isinstance(proposal_or_type, dict):
        change_type = str(proposal_or_type.get("change_type") or "other")
    else:
        change_type = str(proposal_or_type or "other")
    return "price.write" if change_type in PRICE_CHANGE_TYPES else "config.write"


def validate_plan_proposal(
    proposal: dict[str, Any], ops: list[Any]
) -> tuple[int, str, str] | None:
    """校验带着提案编号的变更文档；通过返回 None，否则返回 (状态码, 错误码, 说明)。"""
    if not isinstance(proposal, dict):
        return (404, "tracking_proposal_not_found", "找不到跟踪提案。")
    status = str(proposal.get("status") or "")
    if status != "pending":
        return (409, "tracking_proposal_not_pending", f"提案当前状态为 {status}，只有待处理提案可以确认。")
    change_type = str(proposal.get("change_type") or "other")
    target_op = proposal.get("target_op") or PROPOSAL_TARGET_OPS.get(change_type)
    if not target_op:
        return (422, "tracking_proposal_not_actionable", "该提案只是提醒，不支持确认生效；可以忽略或驳回。")
    if not isinstance(ops, list) or not ops or not all(isinstance(op, dict) for op in ops):
        return (422, "tracking_proposal_mismatch", "变更文档形状不合法。")
    op_names = [str(op.get("op") or "") for op in ops]
    if target_op not in op_names:
        return (422, "tracking_proposal_mismatch", f"变更文档必须包含提案目标操作 {target_op}。")
    if change_type in PRICE_CHANGE_TYPES:
        if not (pricing.has_price_ops(ops) and pricing.is_price_only_ops(ops)):
            return (
                422,
                "tracking_proposal_mismatch",
                "价格类提案的变更文档只能包含价格、规则、套餐、积分包或平台费发布操作。",
            )
        proposal_effective = proposal.get("effective_from")
        if not proposal_effective:
            return (422, "tracking_proposal_mismatch", "价格类提案必须先补齐生效开始时间，才能确认生效。")
        wanted_time = pricing.normalize_price_time(proposal_effective)
        if wanted_time is None:
            return (422, "tracking_proposal_mismatch", "提案的生效开始时间不合法，请先修正。")
        for index, op in enumerate(ops):
            op_time = op.get("effective_from")
            if not op_time:
                return (422, "tracking_proposal_mismatch", f"第 {index + 1} 条操作缺少生效开始时间。")
            if pricing.normalize_price_time(op_time) != wanted_time:
                return (
                    422,
                    "tracking_proposal_mismatch",
                    f"第 {index + 1} 条操作的生效开始时间与提案不一致。",
                )
    elif change_type == "model":
        needed = permissions.actions_for_ops(ops)
        if needed is None or set(needed) != {"config.write"}:
            return (422, "tracking_proposal_mismatch", "模型类提案的变更文档只能包含接入配置操作。")
    else:
        return (422, "tracking_proposal_not_actionable", "该提案不支持确认生效；可以忽略或驳回。")
    provider_id = str(proposal.get("provider_id") or "").strip()
    if provider_id:
        for index, op in enumerate(ops):
            op_provider = str(op.get("provider_id") or "").strip()
            if op_provider and op_provider != provider_id:
                return (
                    422,
                    "tracking_proposal_mismatch",
                    f"第 {index + 1} 条操作的接入方（{op_provider}）与提案（{provider_id}）不一致。",
                )
    return None
