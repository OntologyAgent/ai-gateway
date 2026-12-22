"""pricing_forms：WRITE_KINDS 对应域的表单定义（字段与文案与原注册表逐字一致）。"""

from __future__ import annotations

from server.chat.forms.common import (
    PRICE_NATIVE_OPTIONS,
    _field,
)


def build(prefills: dict) -> dict:
    return {
        "price_publish": {
            "title": "发布价格版本",
            "description": "按模型、服务商、协议面、生效期维护价格表；改价即发布新版本，旧版本保留，生效期不能重叠。单价用币种最小单位 1e-6 × 每百万 token 填整数（USD 即微美元、CNY 即微人民币）。",
            "op": "price.publish",
            "prefill": prefills["prefill_price_publish"],
            "summary": "发布一个模型价格版本（同一 id 自动递增版本；生效期不能重叠）。出表单，不写库。",
            "properties": {
                "draft_id": {"type": "string", "description": "官方计价草案编号（list_official_price_drafts 返回）；给出时用草案预填，其它显式字段优先"},
                "id": {"type": "string", "description": "价格条目编号；已有条目会在当前版本上预填范围与费率"},
                "provider_id": {"type": "string", "description": "服务商编号，留空表示通用兜底"},
                "model": {"type": "string", "description": "模型名"},
                "currency": {"type": "string", "enum": ["USD", "CNY"]},
                "model": {"type": "string", "description": "模型名"},
                "native_format": {"type": "string", "description": "协议面，可空表示不限"},
                "input_price_micros": {"type": "string", "description": "输入单价（1e-6 原币 / 百万 token）"},
                "output_price_micros": {"type": "string", "description": "输出单价（1e-6 原币 / 百万 token）"},
                "cache_read_price_micros": {"type": "string", "description": "缓存读取单价（1e-6 原币 / 百万 token）"},
                "effective_from": {"type": "string", "description": "生效起（带时区 RFC 3339）"},
                "effective_to": {"type": "string", "description": "生效止（带时区 RFC 3339，可空）"},
                "note": {"type": "string", "description": "变更说明，可空"},
            },
            "required": ["id"],
            "hidden": ("proposal_id",),
            "fields": [
                _field("id", "价格条目编号", required=True, placeholder="ds-flash-anthropic"),
                _field("provider_id", "服务商编号（留空 = 通用）", placeholder="deepseek"),
                _field("model", "模型名", required=True, placeholder="deepseek-flash"),
                _field("native_format", "协议面", kind="select", options=PRICE_NATIVE_OPTIONS),
                _field("currency", "币种", required=True, kind="select", options=(("USD", "USD 美元"), ("CNY", "CNY 人民币"))),
                _field("input_price_micros", "输入单价（1e-6 单位 / 百万 token）", required=True, placeholder="300000", help_text="缓存未命中输入；USD 为微美元、CNY 为微人民币，$0.30/M = 300000"),
                _field("output_price_micros", "输出单价（1e-6 单位 / 百万 token）", required=True, placeholder="1200000"),
                _field("cache_read_price_micros", "缓存读取单价（1e-6 单位 / 百万 token）", required=True, placeholder="6000", help_text="不支持缓存的模型填与输入价相同"),
                _field("cache_write_price_micros", "缓存写入单价（可选，1e-6 单位 / 百万 token）", placeholder="留空 = 未单独定价（后续按输入价）"),
                _field("effective_from", "生效起", required=True, kind="datetime", help_text="按本地时区选择；必须晚于同一条目最近版本的生效起，上一开放版本会在此刻关闭"),
                _field("effective_to", "生效止（可选）", kind="datetime", placeholder="留空 = 长期有效"),
                _field("note", "变更说明（可选）", placeholder="依据哪个官方价目表 / 峰时或非高峰价"),
            ],
        },
        "model_alias_upsert": {
            "title": "新建 / 修改模型别名",
            "description": "维护请求名 / 上游回显名到实际模型与计价模型的三段映射：同一别名可改映射或停用，不物理删除；命中启用的别名后按实际模型计算，price_model 为空时按实际模型计价。填完先预览，确认后落库并进审计。",
            "op": "model_alias.upsert",
            "prefill": prefills["prefill_model_alias_upsert"],
            "summary": "新建或修改一个模型别名（alias → actual_model → price_model，可停用）；出表单，不写库。",
            "properties": {
                "alias": {"type": "string", "description": "别名（客户端请求名或上游回显名）"},
                "actual_model": {"type": "string", "description": "实际运行的模型名"},
                "price_model": {"type": "string", "description": "计价条目模型名，可空表示同 actual_model"},
                "enabled": {"type": "boolean", "description": "是否启用，默认 true"},
                "note": {"type": "string", "description": "备注，可空"},
            },
            "required": ["alias", "actual_model"],
            "fields": [
                _field("alias", "别名（请求名 / 上游回显名）", required=True, placeholder="deepseek-v4-flash"),
                _field("actual_model", "实际模型", required=True, placeholder="DeepSeek-V4.1-Flash-1214"),
                _field("price_model", "计价模型（可空，默认同实际模型）", placeholder="deepseek-flash"),
                _field("enabled", "启用", kind="checkbox"),
                _field("note", "备注（可选）", placeholder="旧名仍可调用，按 Flash 价格计费"),
            ],
        },
        "endpoint_price_binding_upsert": {
            "title": "绑定接入点价格",
            "description": "把一个登记库接入点直接绑定到管理库价格条目：判价时先按接入点编号取该条目在事件时间生效的版本；绑定价未生效时回退按模型 / 服务商 / 协议面匹配。填完先预览，确认后落库并进审计。",
            "op": "endpoint_price_binding.upsert",
            "prefill": prefills["prefill_endpoint_price_binding_upsert"],
            "summary": "把接入点绑定到价格条目（同一接入点绑定覆盖旧绑定）；出表单，不写库。",
            "properties": {
                "endpoint_id": {"type": "string", "description": "接入点编号"},
                "price_id": {"type": "string", "description": "价格条目编号"},
                "note": {"type": "string", "description": "备注，可空"},
            },
            "required": ["endpoint_id", "price_id"],
            "fields": [
                _field("endpoint_id", "接入点编号", required=True, placeholder="ds-anthropic-1"),
                _field("price_id", "价格条目编号", required=True, placeholder="ds-flash-anthropic"),
                _field("note", "备注（可选）", placeholder="该接入点固定按 Anthropic 面价格计费"),
            ],
        },
        "endpoint_price_binding_remove": {
            "title": "解除接入点价格绑定",
            "description": "解除接入点与价格条目的绑定；解除后该接入点回退按模型 / 服务商 / 协议面匹配价格。出表单，人确认后落库。",
            "op": "endpoint_price_binding.remove",
            "prefill": prefills["prefill_endpoint_price_binding_remove"],
            "summary": "解除一个接入点的价格绑定；出表单，人确认后落库。",
            "properties": {
                "endpoint_id": {"type": "string", "description": "接入点编号"},
            },
            "required": ["endpoint_id"],
            "fields": [
                _field("endpoint_id", "接入点编号", required=True, placeholder="ds-anthropic-1"),
            ],
        },
    }
