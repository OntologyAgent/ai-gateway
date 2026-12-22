"""v12_forms：V1.2 配额 / 模型组 / 密钥可用模型的写表单定义。"""

from __future__ import annotations

from server.chat.forms.common import _field


def build(prefills: dict) -> dict:
    return {
        "quota_upsert": {
            "title": "新建 / 修改配额策略",
            "description": "组织 / 项目 / 密钥三级配额与限流；留空 = 继承上级，0 = 禁止，-1 = 不限。硬限 + 拒绝时网关返回 429，需要重载生效。",
            "op": "quota.upsert",
            "prefill": prefills["prefill_quota_upsert"],
            "summary": "配置配额或速率限制（组织 / 项目 / 密钥）；先出表单，人确认后才落库。",
            "properties": {
                "scope_kind": {"type": "string", "enum": ["org", "team", "team_member", "project", "user", "key", "agent"]},
                "scope_id": {"type": "string"},
            },
            "required": ["scope_kind", "scope_id"],
            "fields": [
                _field("scope_kind", "范围类型", required=True, kind="select", options=(("org", "组织"), ("team", "团队"), ("team_member", "团队成员"), ("project", "项目"), ("user", "用户"), ("key", "密钥"), ("agent", "Agent"))),
                _field("scope_id", "范围对象编号", required=True, placeholder="o1"),
                _field("period", "周期", kind="select", options=(("day", "按日"), ("month", "按月"), ("total", "按总量"))),
                _field("max_requests", "请求上限", placeholder="留空继承 / 0 禁止 / -1 不限"),
                _field("max_tokens", "令牌上限"),
                _field("max_amount_micros", "金额上限（1e-6）"),
                _field("rpm", "每分钟请求数"),
                _field("tpm", "每分钟令牌数"),
                _field("concurrency", "并发上限"),
                _field("limit_mode", "软限 / 硬限", kind="select", options=(("soft", "软限（只告警）"), ("hard", "硬限（拒绝）"))),
                _field("overage_action", "超额行为", kind="select", options=(("alert", "只告警"), ("reject", "拒绝"), ("downgrade", "降级（预留）"))),
                _field("reason", "理由"),
            ],
        },
        "quota_remove": {
            "title": "移除配额策略",
            "description": "撤销一个范围上的配额与限流限制，需要重载生效。",
            "op": "quota.remove",
            "prefill": prefills["prefill_quota_remove"],
            "summary": "移除一条配额策略；先出表单，人确认后才落库。",
            "properties": {"scope_kind": {"type": "string", "enum": ["org", "team", "team_member", "project", "user", "key", "agent"]}, "scope_id": {"type": "string"}},
            "required": ["scope_kind", "scope_id"],
            "fields": [
                _field("scope_kind", "范围类型", required=True, kind="select", options=(("org", "组织"), ("team", "团队"), ("team_member", "团队成员"), ("project", "项目"), ("user", "用户"), ("key", "密钥"), ("agent", "Agent"))),
                _field("scope_id", "范围对象编号", required=True),
            ],
        },
        "model_group_upsert": {
            "title": "新建 / 修改模型组属性",
            "description": "维护模型组展示信息、对外发布与可见组织；保存需要重载网关。",
            "op": "model_group.upsert",
            "prefill": prefills["prefill_model_group_upsert"],
            "summary": "维护模型组属性与对外发布矩阵；先出表单，人确认后才落库。",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "fields": [
                _field("id", "模型组名", required=True, placeholder="deepseek-chat"),
                _field("display_name", "展示名"),
                _field("description", "简介"),
                _field("published", "对外发布", kind="checkbox"),
                _field("sort_strategy", "排序策略", kind="select", options=(("priority", "优先级降序"), ("alphabetical", "按编号升序"))),
                _field("visibility_mode", "可见性", kind="select", options=(("all", "所有组织"), ("selected", "仅选定组织"))),
                _field("visible_orgs", "可见组织（逗号分隔）"),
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
        "key_set_allowed_models": {
            "title": "限制密钥可用模型",
            "description": "逗号分隔的模型组名单；留空 = 不限制。立即生效，不需要重载。",
            "op": "key.set_allowed_models",
            "prefill": prefills["prefill_key_set_allowed_models"],
            "summary": "设置某把密钥的可用模型范围（可见性）；先出表单，人确认后才落库。",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "fields": [
                _field("id", "密钥编号", required=True, placeholder="vk_..."),
                _field("allowed_models", "可用模型（逗号分隔，留空 = 不限）", placeholder="deepseek-chat,deepseek-v4-pro"),
            ],
        },
    }
