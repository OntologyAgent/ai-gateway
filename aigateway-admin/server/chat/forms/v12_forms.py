"""v12_forms：V1.2 配额 / 模型组 / 密钥可用模型的写表单定义。"""

from __future__ import annotations

from server.chat.forms.common import _field


def build(prefills: dict) -> dict:
    return {
        "quota_upsert": {
            "title": "新建 / 修改配额策略",
            "description": "配置配额与限流（组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent）；留空 = 继承上级（组织是顶层，表示不设组织层限制），0 = 禁止，-1 = 不限；金额按美元填写，最多 6 位小数。组织层、密钥层与团队成员预算保存后下一次请求立即生效、不需要重载；团队、项目、用户、Agent 等其他作用域确认后会自动重载。硬限 + 拒绝时网关返回 429。",
            "op": "quota.upsert",
            "prefill": prefills["prefill_quota_upsert"],
            "summary": "配置配额或速率限制（组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent；组织层、密钥层与团队成员预算立即生效、不需要重载，团队、项目、用户、Agent 等其他作用域确认后自动重载）；先出表单，人确认后才落库。",
            "properties": {
                "scope_kind": {"type": "string", "enum": ["org", "team", "team_member", "project", "user", "key", "agent"]},
                "scope_id": {"type": "string"},
                "max_amount": {"type": "string", "description": "金额上限（美元文本，最多 6 位小数；留空继承 / 0 禁止 / -1 不限）"},
            },
            "required": ["scope_kind", "scope_id"],
            "fields": [
                _field("scope_kind", "范围类型", required=True, kind="select", options=(("org", "组织"), ("team", "团队"), ("team_member", "团队成员"), ("project", "项目"), ("user", "用户"), ("key", "密钥"), ("agent", "Agent"))),
                _field("scope_id", "范围对象编号", required=True, placeholder="o1；团队成员填 团队编号:用户编号", help_text="团队成员范围填「团队编号:用户编号」（team_id:user_id）"),
                _field("period", "周期", kind="select", options=(("day", "按日"), ("month", "按月"), ("total", "按总量"))),
                _field("max_requests", "请求上限", placeholder="留空继承 / 0 禁止 / -1 不限"),
                _field("max_tokens", "令牌上限"),
                _field("max_amount", "金额上限（美元）", placeholder="留空继承 / 0 禁止 / -1 不限；最多 6 位小数", help_text="按美元填写，最多 6 位小数；留空继承 / 0 禁止 / -1 不限"),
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
            "description": "移除一个范围（组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent）上的配额与限流限制：组织层、密钥层与团队成员预算移除后下一次请求立即生效、不需要重载；团队、项目、用户、Agent 等其他作用域确认后会自动重载。",
            "op": "quota.remove",
            "prefill": prefills["prefill_quota_remove"],
            "summary": "移除一条配额策略（组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent；组织层、密钥层与团队成员预算立即生效、不需要重载；团队、项目、用户、Agent 等其他作用域确认后自动重载）；先出表单，人确认后才落库。",
            "properties": {"scope_kind": {"type": "string", "enum": ["org", "team", "team_member", "project", "user", "key", "agent"]}, "scope_id": {"type": "string"}},
            "required": ["scope_kind", "scope_id"],
            "fields": [
                _field("scope_kind", "范围类型", required=True, kind="select", options=(("org", "组织"), ("team", "团队"), ("team_member", "团队成员"), ("project", "项目"), ("user", "用户"), ("key", "密钥"), ("agent", "Agent"))),
                _field("scope_id", "范围对象编号", required=True, placeholder="o1；团队成员填 团队编号:用户编号", help_text="团队成员范围填「团队编号:用户编号」（team_id:user_id）"),
            ],
        },
        "model_group_upsert": {
            "title": "新建 / 修改模型组属性",
            "description": "维护模型组展示信息、对外发布与可见组织；保存需要重载网关。",
            "op": "model_group.upsert",
            "prefill": prefills["prefill_model_group_upsert"],
            "summary": "维护模型组属性与对外发布矩阵；先出表单，人确认后才落库。",
            "properties": {
                "id": {"type": "string"},
                "display_name": {"type": "string"},
                "description": {"type": "string"},
                "published": {"type": "boolean"},
                "sort_strategy": {"type": "string", "enum": ["priority", "alphabetical"]},
                "sort_order": {"type": "integer", "description": "排序值（可选，留空默认）"},
                "default_context_window": {"type": "integer", "description": "默认上下文窗口（可选）"},
                "default_max_output_tokens": {"type": "integer", "description": "默认输出上限（可选）"},
                "visibility_mode": {"type": "string", "enum": ["all", "selected"]},
                "visible_orgs": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["id"],
            "fields": [
                _field("id", "模型组名", required=True, placeholder="deepseek-chat"),
                _field("display_name", "展示名"),
                _field("description", "简介"),
                _field("published", "对外发布", kind="checkbox"),
                _field("sort_strategy", "排序策略", kind="select", options=(("priority", "优先级降序"), ("alphabetical", "按编号升序"))),
                _field("sort_order", "排序值（可选，留空默认）", placeholder="10"),
                _field("default_context_window", "默认上下文窗口（可选）", placeholder="128000"),
                _field("default_max_output_tokens", "默认输出上限（可选）", placeholder="8192"),
                _field("visibility_mode", "可见性", kind="select", options=(("all", "所有组织"), ("selected", "仅选定组织"))),
                _field("visible_orgs", "可见组织（逗号分隔）"),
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
