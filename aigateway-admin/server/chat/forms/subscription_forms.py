"""subscription_forms：WRITE_KINDS 对应域的表单定义（字段与文案与原注册表逐字一致）。"""

from __future__ import annotations

from server.chat.forms.common import (
    _SUBSCRIPTION_SCOPE_OPTIONS,
    _field,
    _subscription_template_options,
)


def build(prefills: dict) -> dict:
    return {
        "subscription_create": {
            "title": "新建订阅",
            "description": "从官方订阅模板选择厂商档位与周期（连续包月 / 包季 / 包年），填订阅编号、起始日期与账号标识；提交后先生成订阅套餐版本（最新套餐不存在时）与订阅持有实例，预览确认后才落库。同一订阅下可再绑定多个接入共享成本池。",
            "op": "billing_plan_holding.upsert",
            "prefill": prefills["prefill_subscription_create"],
            "summary": "按订阅模板新建一个订阅（选模板、周期、订阅编号、起始日期、账号）；出表单，不写库。",
            "properties": {
                "template_id": {"type": "string", "description": "订阅模板编号（先从 list_subscription_templates 选）"},
                "term": {"type": "string", "enum": ["month", "quarter", "year"], "description": "周期：month 连续包月 / quarter 连续包季 / year 连续包年"},
                "subscription_id": {"type": "string", "description": "订阅编号（小写字母、数字、-、_，最长 64）；不给则按模板与日期生成"},
                "date": {"type": "string", "description": "订阅起始日期 YYYY-MM-DD，默认今天"},
                "account_ref": {"type": "string", "description": "服务商账号标识（可选，≤128 字）"},
                "note": {"type": "string", "description": "备注（可选，≤256 字）"},
                "preset_id": {"type": "string", "description": "未给 template_id 时按厂商模板键匹配，例如 zhipu-coding / moonshot / minimax"},
                "product_line": {"type": "string", "description": "未给 template_id 时按产品线匹配，例如 glm_coding / kimi_code / minimax_m_plan"},
                "plan_id": {"type": "string", "description": "未给 template_id 时按套餐编号匹配"},
                "tier": {"type": "string", "description": "未给 template_id 时按档位匹配，例如 lite / Plus / Go"},
                "model": {"type": "string", "description": "未给 template_id 时按覆盖模型匹配，例如 glm-5.4"},
            },
            "required": [],
            "fields": [
                _field("template_id", "订阅模板（厂商 · 档位）", required=True, kind="select", options=_subscription_template_options()),
                _field("term", "计费周期", required=True, kind="select", options=(("month", "连续包月"), ("quarter", "连续包季"), ("year", "连续包年"))),
                _field("subscription_id", "订阅编号", required=True, placeholder="sub-glm-coding-lite-20261217", help_text="小写字母、数字、- 和 _，最长 64 字节；建好后不可改"),
                _field("date", "起始日期（YYYY-MM-DD）", required=True, placeholder="2026-12-17", help_text="按本地日期填写；落库时起点与周期到期时间换算为 UTC"),
                _field("account_ref", "服务商账号标识（可选）", placeholder="acct-1 / 订阅账号"),
                _field("note", "备注（可选）", placeholder="周期说明或发票信息（不含密码或密钥）"),
            ],
        },
        "subscription_binding_upsert": {
            "title": "绑定接入到订阅",
            "description": "把接入方 / 接入点 / 虚拟密钥 / 组织 / 主体绑定到一个订阅；一个接入只能绑定一个订阅（冲突会被拒绝）。绑定后该接入的用量归入订阅成本池。",
            "op": "subscription_binding.upsert",
            "prefill": prefills["prefill_subscription_binding_upsert"],
            "summary": "把某个接入范围绑定到订阅；出表单，人确认后落库。",
            "properties": {
                "holding_id": {"type": "string", "description": "订阅编号"},
                "scope_kind": {"type": "string", "enum": ["provider_id", "endpoint_id", "virtual_key", "org", "subject"], "description": "绑定范围类型：接入方 / 接入点 / 虚拟密钥 / 组织 / 主体"},
                "scope_value": {"type": "string", "description": "绑定范围取值（对应编号）"},
            },
            "required": ["holding_id", "scope_kind", "scope_value"],
            "fields": [
                _field("holding_id", "订阅编号", required=True, placeholder="sub-glm-coding-lite-20261217"),
                _field("scope_kind", "绑定范围类型", required=True, kind="select", options=_SUBSCRIPTION_SCOPE_OPTIONS),
                _field("scope_value", "范围取值（接入方 / 接入点 / 虚拟密钥 / 组织 / 主体编号）", required=True, placeholder="zhipu-coding"),
            ],
        },
        "subscription_binding_remove": {
            "title": "解除订阅绑定",
            "description": "解除一条订阅与接入方 / 接入点 / 虚拟密钥 / 组织 / 主体的绑定；解除后该接入的用量不再归入这个订阅，另一订阅可再绑定它。",
            "op": "subscription_binding.remove",
            "prefill": prefills["prefill_subscription_binding_remove"],
            "summary": "解除一条订阅绑定；出表单，人确认后落库。",
            "properties": {
                "holding_id": {"type": "string", "description": "订阅编号"},
                "scope_kind": {"type": "string", "enum": ["provider_id", "endpoint_id", "virtual_key", "org", "subject"], "description": "绑定范围类型：接入方 / 接入点 / 虚拟密钥 / 组织 / 主体"},
                "scope_value": {"type": "string", "description": "绑定范围取值（对应编号）"},
            },
            "required": ["holding_id", "scope_kind", "scope_value"],
            "fields": [
                _field("holding_id", "订阅编号", required=True, placeholder="sub-glm-coding-lite-20261217"),
                _field("scope_kind", "绑定范围类型", required=True, kind="select", options=_SUBSCRIPTION_SCOPE_OPTIONS),
                _field("scope_value", "范围取值（接入方 / 接入点 / 虚拟密钥 / 组织 / 主体编号）", required=True, placeholder="zhipu-coding"),
            ],
        },
        "subscription_cost_record": {
            "title": "录入订阅账单",
            "description": "按账期录入某订阅本期实际账单金额（原币，元 / 美元，最多 6 位小数），覆盖该订阅当期的自动摊销。敏感操作需二次验证。",
            "op": "subscription_cost.record",
            "prefill": prefills["prefill_subscription_cost_record"],
            "summary": "录入一个订阅某账期的实际账单金额；出表单，人确认后落库（敏感操作需二次验证）。",
            "properties": {
                "period": {"type": "string", "description": "账期 YYYY-MM，默认当月"},
                "holding_id": {"type": "string", "description": "订阅编号"},
                "amount": {"type": "string", "description": "本期实际金额（元 / 美元，最多 6 位小数）"},
                "invoice_ref": {"type": "string", "description": "对账凭证号 / 发票号（可选，≤128 字）"},
                "note": {"type": "string", "description": "备注（可选，≤256 字）"},
            },
            "required": ["holding_id", "amount"],
            "fields": [
                _field("period", "账期（YYYY-MM）", required=True, placeholder="2026-12"),
                _field("holding_id", "订阅编号", required=True, placeholder="sub-glm-coding-lite-20261217"),
                _field("amount", "本期实际金额（元 / 美元）", required=True, placeholder="如 944", help_text="原币金额，最多 6 位小数；提交后覆盖该订阅当期自动摊销"),
                _field("invoice_ref", "对账凭证号（可选）", required=False, placeholder="发票 / 订单号（不含密码或密钥）"),
                _field("note", "备注（可选）", required=False),
            ],
        },
        "tracking_proposal_ignore": {
            "title": "忽略跟踪提案",
            "description": "忽略一条上游动态跟踪提案并记录理由；只改提案状态，不写入任何配置，不需要重载网关。",
            "op": "tracking.proposal.ignore",
            "prefill": prefills["prefill_tracking_proposal_decision"],
            "summary": "忽略一条上游动态跟踪提案，必须填写理由；出表单，人确认后才写库。",
            "properties": {
                "proposal_id": {"type": "string", "description": "提案编号"},
                "reason": {"type": "string", "description": "忽略理由（必填，最长 500 字）"},
            },
            "required": ["proposal_id", "reason"],
            "submit_label": "下一步：确认忽略",
            "fields": [
                _field("proposal_id", "提案编号", required=True, placeholder="tp_…"),
                _field("title", "提案标题（只读展示）", placeholder=""),
                _field("status", "当前状态（只读展示）", placeholder=""),
                _field("reason", "忽略理由（必填）", required=True, kind="textarea", placeholder="最长 500 字", help_text="记录在跟踪事件与提案上，便于审计"),
            ],
        },
        "tracking_proposal_reject": {
            "title": "驳回跟踪提案",
            "description": "驳回一条上游动态跟踪提案并记录理由；驳回后不参与合并，不写入任何配置，不需要重载网关。",
            "op": "tracking.proposal.reject",
            "prefill": prefills["prefill_tracking_proposal_decision"],
            "summary": "驳回一条上游动态跟踪提案，必须填写理由；出表单，人确认后才写库。",
            "properties": {
                "proposal_id": {"type": "string", "description": "提案编号"},
                "reason": {"type": "string", "description": "驳回理由（必填，最长 500 字）"},
            },
            "required": ["proposal_id", "reason"],
            "submit_label": "下一步：确认驳回",
            "fields": [
                _field("proposal_id", "提案编号", required=True, placeholder="tp_…"),
                _field("title", "提案标题（只读展示）", placeholder=""),
                _field("status", "当前状态（只读展示）", placeholder=""),
                _field("reason", "驳回理由（必填）", required=True, kind="textarea", placeholder="最长 500 字", help_text="记录在跟踪事件与提案上，便于审计"),
            ],
        },
        "subscription_lifecycle_run": {
            "title": "检查订阅续费与失效",
            "description": "按上游套餐状态检查订阅：符合条件时顺延 ends_at，明确无套餐时立即失效，401/403 连续 3 次后失效并停用绑定接入方与线路、重载网关；需要二次验证。",
            "op": "billing_plan.lifecycle.run",
            "prefill": prefills["prefill_subscription_lifecycle_run"],
            "summary": "手动触发一轮订阅续费 / 失效检查（需二次验证）；出确认表单，验证通过后执行。",
            "properties": {},
            "required": [],
            "submit_label": "下一步：确认检查",
            "fields": [
                _field("scope", "将执行（只读展示）", placeholder=""),
            ],
        },
        "cost_allocation_run": {
            "title": "重算账期分摊草稿",
            "description": "按指定账期重新计算订阅固定费分摊草稿（组织 / 项目 / 模型 / 密钥）；不覆盖已确认账单，结果少于账期确认与调整。",
            "op": "subscription_cost.allocation_run",
            "prefill": prefills["prefill_cost_allocation_run"],
            "summary": "重算一个账期的订阅成本分摊草稿；出表单，人确认后才执行。",
            "properties": {"period": {"type": "string", "description": "账期 YYYY-MM"}},
            "required": ["period"],
            "submit_label": "下一步：确认重算",
            "fields": [
                _field("period", "账期（YYYY-MM）", required=True, placeholder="2026-12", help_text="按统计账期填写；留空默认当月"),
                _field("scope", "将执行（只读展示）"),
            ],
        },
    }
