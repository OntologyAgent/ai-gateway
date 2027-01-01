"""写表单值的服务端唯一校验源（#237：字段级结构化错误 + 74 类完整规则）。

- `validate_detailed` 返回 `[{field, label, message}]`，供 /api/forms/validate、/api/change/plan
  与独立写路由统一消费；
- `validate_values` 保留旧的字符串列表输出，供 propose 草稿与历史调用兼容；
- 表单值先归一为扁平表示（复选框 true/false、列表逗号分隔、JSON 文本），
  原生布尔 / 数字 / 数组 / 对象与表单文本等价。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from server.core.catalog_schema import PRICE_CURRENCIES
from server.system.alerts import EMAIL_RE, ENV_REF_RE, RULE_KINDS
from server.chat.forms.common import MODALITIES, NATIVE_FORMATS, _template_catalog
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

_SIMPLE_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_PATH_ID_RE = re.compile(r"^[A-Za-z0-9._/:-]{1,64}$")
_TEAM_MEMBER_SCOPE_ID_RE = re.compile(r"^[a-z0-9_-]+:[a-z0-9_-]+$")
_ENV_REF_RE = ENV_REF_RE
_LOGO_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_EFFORT_LEVEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_MAX_EFFORT_LEVELS = 16
_JSON_FIELDS = frozenset({
    "condition_json",
    "effect_json",
    "price_json",
    "quotas_json",
    "credit_charge_json",
    "rate_limits_json",
    "overage_json",
    "eligibility_json",
    "application_json",
    "refund_json",
    "limits_json",
    "validity_json",
    "credits_json",
    "config_json",
    "rule_json",
})
_LIST_FIELDS = frozenset({
    "input_modalities",
    "effort_levels",
    "visible_orgs",
    "allowed_models",
    "models",
    "channel_ids",
    "recipients",
    "subscriber_roles",
    "kinds",
    "to",
})


class _Errors:
    """带字段归属的错误收集器；label 统一取表单字段定义，message 保持旧文案。"""

    def __init__(self, meta: dict, *, partial: bool = False, present_fields: set[str] | None = None):
        self.meta = meta
        self.items: list[dict] = []
        self.labels = {field["name"]: field.get("label") or field["name"] for field in meta.get("fields") or []}
        self.partial = partial
        self.present_fields = present_fields

    def present(self, field: str) -> bool:
        return self.present_fields is None or field in self.present_fields

    def add(self, field: str, message: str) -> None:
        self.items.append({
            "field": field,
            "label": self.labels.get(field) or field,
            "message": message,
        })

    def strings(self) -> list[str]:
        return [item["message"] for item in self.items]


def normalize_values(meta: dict, values: object) -> dict:
    """把原生 JSON 值与表单文本等价归一（不补默认值、不裁剪已提交值）。"""
    if not isinstance(values, dict):
        return {}
    fields = {field["name"]: field for field in meta.get("fields") or []}
    result: dict = {}
    for key, raw in values.items():
        field = fields.get(key)
        field_type = (field or {}).get("type")
        if raw is None:
            result[key] = ""
        elif key in _JSON_FIELDS:
            if isinstance(raw, (dict, list)):
                try:
                    result[key] = json.dumps(raw, ensure_ascii=False)
                except (TypeError, ValueError):
                    result[key] = str(raw)
            else:
                result[key] = str(raw)
        elif field_type == "checkbox":
            if isinstance(raw, bool):
                result[key] = "true" if raw else "false"
            elif isinstance(raw, (int, float)) and raw in (0, 1):
                result[key] = "true" if raw == 1 else "false"
            else:
                text = str(raw).strip().lower()
                if text in ("1", "true", "yes", "on"):
                    result[key] = "true"
                elif text in ("0", "false", "no", "off", ""):
                    result[key] = "false"
                else:
                    result[key] = text
        elif key in _LIST_FIELDS or field_type == "multiselect":
            if isinstance(raw, (list, tuple)):
                result[key] = ", ".join(str(item).strip() for item in raw if str(item).strip())
            else:
                result[key] = str(raw)
        elif isinstance(raw, bool):
            result[key] = "true" if raw else "false"
        elif isinstance(raw, (int, float)):
            result[key] = str(raw)
        elif isinstance(raw, (list, tuple)):
            result[key] = ", ".join(str(item) for item in raw)
        elif isinstance(raw, dict):
            try:
                result[key] = json.dumps(raw, ensure_ascii=False)
            except (TypeError, ValueError):
                result[key] = str(raw)
        else:
            result[key] = str(raw)
    return result


def _text(values: dict, key: str) -> str:
    raw = values.get(key)
    return "" if raw is None else str(raw)


def _trim(values: dict, key: str) -> str:
    return _text(values, key).strip()


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.replace("，", ",").split(",") if item.strip()]


def _valid_https_url(raw: str) -> bool:
    trimmed = raw.strip()
    return (
        trimmed.startswith("https://")
        and len(trimmed) > len("https://")
        and not any(ch.isspace() for ch in trimmed)
    )


def _valid_base_url(raw: str) -> bool:
    try:
        parsed = urlparse(raw.strip())
    except ValueError:
        return False
    if parsed.scheme == "https":
        return bool(parsed.hostname)
    if parsed.scheme == "http":
        host = parsed.hostname or ""
        return host == "localhost" or host == "::1" or host.startswith("127.")
    return False


def _control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _field_errors(meta: dict, values: dict, errors: _Errors) -> None:
    for field in meta.get("fields") or []:
        name = field["name"]
        if not errors.present(name):
            continue
        label = field["label"]
        raw = values.get(name)
        text = "" if raw is None else str(raw).strip()
        if field.get("required") and not text:
            if not errors.partial:
                errors.add(name, label + " 必填")
            continue
        enum = field.get("enum")
        if enum and text:
            if field.get("type") == "multiselect" or name in _LIST_FIELDS:
                parts = _split_csv(text)
                bad = next((part for part in parts if part not in enum), None)
                if bad is not None:
                    errors.add(name, label + " 只能是 " + " / ".join(enum))
            elif text not in enum:
                errors.add(name, label + " 只能是 " + " / ".join(enum))


def _validate_simple_id(kind: str, values: dict, errors: _Errors, *, field: str = "id", label: str = "编号", pattern: re.Pattern = _SIMPLE_ID_RE) -> None:
    value = _trim(values, field)
    if value and not pattern.fullmatch(value):
        errors.add(field, label + " 非法（只允许小写字母、数字、- _，1 到 64 字节）")


def _validate_tracking_run(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    provider_id = _trim(values, "provider_id")
    source_id = _trim(values, "source_id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("provider_id", "接入方编号 非法（1 到 64 字节，只含小写字母、数字和 - _）")
    if source_id and not _SIMPLE_ID_RE.fullmatch(source_id):
        errors.add("source_id", "数据源编号 非法（1 到 64 字节，只含小写字母、数字和 - _）")
    if source_id and not provider_id:
        errors.add("source_id", "填数据源编号时必须同时填接入方编号")


def _validate_tracking_proposal(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    pid = _trim(values, "proposal_id")
    if pid and not _PATH_ID_RE.fullmatch(pid):
        errors.add("proposal_id", "提案编号 非法（1 到 64 字节，只含字母、数字和 - _）")
    reason_text = _trim(values, "reason")
    if len(reason_text) > 500:
        errors.add("reason", "理由 最长 500 个字（现在 %d 个）" % len(reason_text))
    if _control_chars(reason_text):
        errors.add("reason", "理由 不能包含控制字符")


def _validate_key_rotate(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    grace_text = _trim(values, "grace_hours")
    if grace_text or not partial:
        try:
            hours = float(grace_text)
        except (TypeError, ValueError):
            if grace_text:
                errors.add("grace_hours", "旧密钥宽限期（小时） 要是数字")
        else:
            if not (0 < hours <= 8760):
                errors.add("grace_hours", "旧密钥宽限期（小时） 要在 0 到 8760 之间")
    for field_name, label in (("project_id", "新密钥所属项目"), ("application_id", "新密钥应用"), ("tool_id", "新密钥工具")):
        text = _trim(values, field_name)
        if text and not _PATH_ID_RE.fullmatch(text):
            errors.add(field_name, label + " 非法（1 到 64 字节，只含字母、数字和 - _ . / :）")
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "新密钥备注 最长 256 个字（现在 %d 个）" % len(note_text))
    new_expires = _trim(values, "new_expires_at")
    if new_expires:
        _validate_expiry_value(new_expires, errors, "new_expires_at", "新密钥到期时间", "留空表示永不过期")


def _validate_expiry_value(raw: str, errors: _Errors, field: str, label: str, hint: str) -> None:
    parsed = _parse_price_time(raw)
    if parsed is None:
        errors.add(field, label + " 要是带时区的秒级 RFC 3339（" + hint + "）")
        return
    if parsed <= datetime.now(timezone.utc):
        errors.add(field, label + " 必须晚于当前时刻；" + hint)


def _validate_org_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    org_id = _trim(values, "id")
    if org_id and not _SIMPLE_ID_RE.fullmatch(org_id):
        errors.add("id", "组织编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    name_text = _trim(values, "name")
    if len(name_text) > 64:
        errors.add("name", "展示名 最长 64 个字（现在 %d 个）" % len(name_text))
    if _control_chars(name_text):
        errors.add("name", "展示名 不能包含控制字符")
    center = _trim(values, "cost_center")
    if len(center) > 64:
        errors.add("cost_center", "成本中心 最长 64 个字（现在 %d 个）" % len(center))
    if _control_chars(center):
        errors.add("cost_center", "成本中心 不能包含控制字符")
    for item in _split_csv(_text(values, "models")):
        if not _PATH_ID_RE.fullmatch(item):
            errors.add("models", "可用模型名称非法：" + item)


def _validate_dictionary(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    item_id = _trim(values, "id")
    if item_id and not _PATH_ID_RE.fullmatch(item_id):
        errors.add("id", "条目编号 非法（1 到 64 字节，只含字母、数字和 - _ . / :）")
    name_text = _trim(values, "name")
    if len(name_text) > 64:
        errors.add("name", "名称 最长 64 个字（现在 %d 个）" % len(name_text))


def _validate_setting_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    from server.core.mcp_policy import validate_policy_value
    from server.usage.summary import parse_offset_minutes

    key = _trim(values, "key") or "usage.day_offset"
    value_text = _trim(values, "value")
    if key == "mcp.policy":
        if value_text:
            _policy, policy_errors = validate_policy_value(value_text)
            for message in policy_errors:
                errors.add("value", message)
        return
    if key != "usage.day_offset":
        # 其他设置键（如 routing.policy / upstream.timing / circuit.policy）由网关 validate_setting 校验。
        return
    if value_text and parse_offset_minutes(value_text) is None:
        errors.add("value", "新的统计时区 要是 UTC 或 ±HH:MM（范围 -12:00～+14:00）")


_ROUTING_POLICY_FIELD_RANGES: tuple[tuple[str, str, int, int], ...] = (
    ("connect_timeout_ms", "连接超时（毫秒）", 1, 600000),
    ("headers_timeout_ms", "响应头超时（毫秒）", 1, 600000),
    ("max_retries", "最大重试次数", 0, 10),
    ("failure_threshold", "熔断连续失败阈值", 1, 1000),
    ("open_cooldown_ms", "熔断冷却（毫秒）", 0, 3600000),
    ("half_open_successes", "半开恢复成功次数", 1, 1000),
    ("half_open_permits", "半开探测名额", 1, 1000),
)
_ROUTING_CANDIDATE_LIMIT = 16


def _validate_routing_policy_update(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    for field_name, label, lower, upper in _ROUTING_POLICY_FIELD_RANGES:
        raw = _trim(values, field_name)
        if not raw:
            continue
        if not re.fullmatch(r"-?\d+", raw):
            errors.add(field_name, label + " 要是整数")
            continue
        number = int(raw)
        if number < lower or number > upper:
            errors.add(field_name, label + " 要在 %d 到 %d 之间" % (lower, upper))
    order_text = _trim(values, "candidate_order")
    order = _split_csv(order_text) if order_text else []
    structural_error = False
    if len(order) > _ROUTING_CANDIDATE_LIMIT:
        errors.add("candidate_order", "候选顺序 最多 %d 个接入点（现在 %d 个）" % (_ROUTING_CANDIDATE_LIMIT, len(order)))
        structural_error = True
    bad_id = next((item for item in order if not _SIMPLE_ID_RE.fullmatch(item)), None)
    if bad_id is not None:
        errors.add("candidate_order", "候选顺序里的接入点编号非法：%s（只允许小写字母、数字、- _，1 到 64 字节）" % bad_id)
        structural_error = True
    duplicate = next((item for item in order if order.count(item) > 1), None)
    if duplicate is not None:
        errors.add("candidate_order", "候选顺序里有重复的接入点：%s" % duplicate)
        structural_error = True
    if order and not structural_error:
        from server import main as admin_main
        from server.system.catalog_governance import check_candidate_order_endpoints

        problem = check_candidate_order_endpoints(order, getattr(admin_main, "REGISTRY_DB", None))
        if problem:
            errors.add("candidate_order", problem)


def _validate_mcp_policy_update(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    from server.core.mcp_policy import normalize_origin_entry, validate_policy_value

    origins_text = _text(values, "allowed_origins")
    origins: list[str] = []
    for raw in re.split(r"[\n,]", origins_text):
        line = raw.strip()
        if not line:
            continue
        normalized, err = normalize_origin_entry(line)
        if err:
            errors.add("allowed_origins", "允许来源非法（%s）：%s" % (line, err))
        elif normalized is not None:
            origins.append(normalized)
    payload: dict = {"allowed_origins": origins}
    for field in (
        "max_tool_rounds",
        "request_timeout_ms",
        "max_retries",
        "failure_threshold",
        "open_cooldown_ms",
        "half_open_successes",
        "half_open_permits",
    ):
        raw = _trim(values, field)
        if not raw:
            continue
        if not re.fullmatch(r"-?\d+", raw):
            errors.add(field, "%s 要是整数" % field)
            continue
        payload[field] = int(raw)
    _normalized, policy_errors = validate_policy_value(payload, allow_json_text=False)
    for message in policy_errors:
        errors.add("value", message)


def _validate_mcp_credential_set(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    from server.core.mcp_policy import (
        normalize_origin_entry,
        validate_credential_secret,
    )

    origin = _trim(values, "origin")
    if origin:
        _normalized, err = normalize_origin_entry(origin)
        if err:
            errors.add("origin", "MCP 凭证来源非法（%s）：%s" % (origin, err))
    secret = _text(values, "secret")
    if secret:
        for message in validate_credential_secret(secret):
            errors.add("secret", message)
    elif not partial:
        errors.add("secret", "MCP 凭证密钥不能为空")


def _validate_mcp_credential_remove(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    from server.core.mcp_policy import normalize_origin_entry

    origin = _trim(values, "origin")
    if origin:
        _normalized, err = normalize_origin_entry(origin)
        if err:
            errors.add("origin", "MCP 凭证来源非法（%s）：%s" % (origin, err))


def _validate_price_time_fields(values: dict, errors: _Errors) -> tuple[datetime | None, None]:
    from_text = _trim(values, "effective_from")
    from_dt = _parse_price_time(from_text) if from_text else None
    if from_text and (from_dt is None or from_dt.timestamp() < 0):
        errors.add("effective_from", "生效起 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
    to_text = _trim(values, "effective_to")
    if to_text:
        to_dt = _parse_price_time(to_text)
        if to_dt is None or to_dt.timestamp() < 0:
            errors.add("effective_to", "生效止 要是带时区的秒级 RFC 3339（且不早于 1970-01-01T00:00:00Z）")
        elif from_dt is not None and to_dt <= from_dt:
            errors.add("effective_to", "生效止 必须晚于生效起")
    return from_dt, None


def _validate_price_publish(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    item_id = _trim(values, "id")
    if item_id and not _SIMPLE_ID_RE.fullmatch(item_id):
        errors.add("id", "价格条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = _trim(values, "provider_id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("provider_id", "服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    model_name = _trim(values, "model")
    if len(model_name) > 128:
        errors.add("model", "模型名 最长 128 个字符（现在 %d 个）" % len(model_name))
    if _control_chars(model_name):
        errors.add("model", "模型名 不能有控制字符")
    currency = _trim(values, "currency").upper() or "USD"
    if currency not in PRICE_CURRENCIES:
        errors.add("currency", "币种 只能是 USD / CNY")
    for key, label in (
        ("input_price_micros", "输入单价"),
        ("output_price_micros", "输出单价"),
        ("cache_read_price_micros", "缓存读取单价"),
        ("cache_write_price_micros", "缓存写入单价"),
    ):
        text = _trim(values, key)
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            errors.add(key, label + " 要是整数（1e-6 单位 / 百万 token）")
            continue
        if number < 0:
            errors.add(key, label + " 不能为负数")
        elif number > 1_000_000_000:
            errors.add(key, label + " 超出上限 1000000000（原币 1000 / 百万 token）")
    _validate_price_time_fields(values, errors)
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_provider_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    provider_id = _trim(values, "id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("id", "接入方编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    if partial:
        # 出表单草稿：库里旧行可能带着早期放宽的展示列值，先让表单打开供人修正，提交态再严格拦。
        return
    logo = _trim(values, "logo")
    if logo and not _SIMPLE_ID_RE.fullmatch(logo):
        errors.add("logo", "图标名 非法（只允许小写字母、数字、- _，不是图片地址）")
    color = _trim(values, "logo_color")
    if color and not _LOGO_COLOR_RE.fullmatch(color):
        errors.add("logo_color", "品牌色 必须是 #RRGGBB 形式的颜色")
    kind = _trim(values, "type")
    if kind and not _SIMPLE_ID_RE.fullmatch(kind):
        errors.add("type", "接入方类型 非法（只允许小写字母、数字、- _）")
    for key, label in (("website", "官网"), ("api_key_url", "去取密钥的地址")):
        url = _trim(values, key)
        if url and not _valid_https_url(url):
            errors.add(key, label + " 必须是 https 地址")
    sort_text = _trim(values, "sort_order")
    if sort_text:
        try:
            int(sort_text)
        except ValueError:
            errors.add("sort_order", "排序 要是整数")


def _validate_provider_set_secret(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    provider_id = _trim(values, "id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("id", "接入方编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    secret = _text(values, "secret")
    trimmed = secret.strip()
    if secret and len(trimmed) < 8:
        errors.add("secret", "上游密钥 至少 8 个字符")
    if len(trimmed) > 512:
        errors.add("secret", "上游密钥 太长（最多 512 个字符）")
    if secret and any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in secret):
        errors.add("secret", "上游密钥 不能有空白或控制字符（多半是复制时带了换行）")


def _validate_endpoint_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    endpoint_id = _trim(values, "id")
    if endpoint_id and not _SIMPLE_ID_RE.fullmatch(endpoint_id):
        errors.add("id", "接入点编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    native_format = _trim(values, "native_format")
    if native_format and native_format not in NATIVE_FORMATS:
        errors.add("native_format", "协议面 只能是 " + " / ".join(NATIVE_FORMATS))
    model_kind = _trim(values, "model_kind")
    if model_kind and model_kind != "chat":
        errors.add("model_kind", "模型类型 目前只支持 chat")
    priority_text = _trim(values, "priority")
    if priority_text:
        try:
            priority = int(priority_text)
        except ValueError:
            errors.add("priority", "优先级 要是整数")
        else:
            if not (0 <= priority <= 10000):
                errors.add("priority", "优先级 要在 0 到 10000 之间")
    for key, label in (("context_window", "上下文窗口"), ("max_output_tokens", "输出上限")):
        text = _trim(values, key)
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            errors.add(key, label + " 要是正整数")
        else:
            if number <= 0:
                errors.add(key, label + " 要是正整数")
    base_url = _trim(values, "base_url")
    if base_url and not _valid_base_url(base_url):
        errors.add("base_url", "基础地址 只接受 https，或本机 loopback 的 http")
    modalities = _trim(values, "input_modalities")
    if modalities:
        parts = _split_csv(modalities)
        bad = next((item for item in parts if item not in MODALITIES), None)
        if bad is not None:
            errors.add("input_modalities", "输入模态 只能是 " + " / ".join(MODALITIES))
        elif "text" not in parts:
            errors.add("input_modalities", "输入模态 必须包含 text（对话模型至少收文本）")
    levels_text = _trim(values, "effort_levels")
    levels: list[str] | None = None
    if levels_text:
        levels = _split_csv(levels_text)
        if len(levels) > _MAX_EFFORT_LEVELS:
            errors.add("effort_levels", "思考档位 最多 %d 个，现在 %d 个" % (_MAX_EFFORT_LEVELS, len(levels)))
        repeated = next((item for item in levels if levels.count(item) > 1), None)
        if repeated is not None:
            errors.add("effort_levels", "思考档位 里有重复的：" + repeated)
        bad = next((item for item in levels if not _EFFORT_LEVEL_RE.fullmatch(item)), None)
        if bad is not None:
            errors.add("effort_levels", "思考档位 名不合法：小写字母开头，只能用小写字母、数字、- 和 _，最长 32 个字符")
    default = _trim(values, "effort_default")
    if default:
        if not _EFFORT_LEVEL_RE.fullmatch(default):
            errors.add("effort_default", "默认档位 非法（小写字母开头的档位名）")
        elif levels is None:
            errors.add("effort_default", "设了默认档位 就要同时填思考档位（默认档位必须是档位之一）")
        elif not levels:
            errors.add("effort_default", "思考档位 是空的（没有档位），就不能再设默认档位")
        elif default not in levels:
            errors.add("effort_default", "默认档位 必须是思考档位里的一个")


def _validate_model_alias_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    for key, label in (("alias", "别名"), ("actual_model", "实际模型"), ("price_model", "计价模型")):
        text = _trim(values, key)
        if key == "price_model" and not text:
            continue
        if len(text) > 128:
            errors.add(key, label + " 最长 128 个字符（现在 %d 个）" % len(text))
        if _control_chars(text):
            errors.add(key, label + " 不能有控制字符")
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_endpoint_price_binding_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    for key, label in (("endpoint_id", "接入点编号"), ("price_id", "价格条目编号")):
        text = _trim(values, key)
        if text and not _SIMPLE_ID_RE.fullmatch(text):
            errors.add(key, label + " 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_endpoint_price_binding_remove(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    text = _trim(values, "endpoint_id")
    if text and not _SIMPLE_ID_RE.fullmatch(text):
        errors.add("endpoint_id", "接入点编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")


def _validate_price_rule_publish(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    rule_id = _trim(values, "id")
    if rule_id and not _SIMPLE_ID_RE.fullmatch(rule_id):
        errors.add("id", "规则条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = _trim(values, "provider_id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("provider_id", "服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    model_name = _trim(values, "model")
    if len(model_name) > 128:
        errors.add("model", "模型名 最长 128 个字符（现在 %d 个）" % len(model_name))
    if _control_chars(model_name):
        errors.add("model", "模型名 不能有控制字符")
    currency = _trim(values, "currency").upper() or "USD"
    if currency not in PRICE_CURRENCIES:
        errors.add("currency", "币种 只能是 USD / CNY")
    model_type = _trim(values, "pricing_model_type") or "rule_set"
    rule_text = _trim(values, "rule_json")
    rule_obj = None
    if rule_text:
        try:
            rule_obj = json.loads(rule_text)
        except ValueError:
            errors.add("rule_json", "规则内容（rule_json） 不是合法 JSON")
        else:
            if not isinstance(rule_obj, dict):
                errors.add("rule_json", "规则内容（rule_json） 必须是 JSON 对象（以 { 开头）")
                rule_obj = None
    if model_type not in pricing_engine_service.PRICING_MODEL_TYPES:
        errors.add("pricing_model_type", "定价模型类型 只能是 " + " / ".join(pricing_engine_service.PRICING_MODEL_TYPES))
    elif rule_obj is not None:
        try:
            pricing_engine_service.validate_rule_document(model_type, rule_obj)
        except pricing_engine_service.PricingConfigError as exc:
            errors.add("rule_json", "规则内容（rule_json） 校验未通过：" + str(exc))
    base_price_id = _trim(values, "base_price_id")
    if base_price_id and not _SIMPLE_ID_RE.fullmatch(base_price_id):
        errors.add("base_price_id", "基础价格编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    _validate_price_time_fields(values, errors)
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_provider_fee_publish(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    item_id = _trim(values, "id")
    if item_id and not _SIMPLE_ID_RE.fullmatch(item_id):
        errors.add("id", "费用条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = _trim(values, "provider_id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("provider_id", "服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    name_text = _trim(values, "name")
    if len(name_text) > 128:
        errors.add("name", "费用名称 最长 128 个字（现在 %d 个）" % len(name_text))
    if _control_chars(name_text):
        errors.add("name", "费用名称 不能有控制字符")
    group_text = _trim(values, "stack_group")
    if group_text and not _SIMPLE_ID_RE.fullmatch(group_text):
        errors.add("stack_group", "分组 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    condition_text = _trim(values, "condition_json")
    condition_obj: object = {}
    if condition_text:
        try:
            condition_obj = json.loads(condition_text)
        except ValueError:
            errors.add("condition_json", "条件内容（condition_json） 不是合法 JSON")
            condition_obj = None
        else:
            if not isinstance(condition_obj, dict):
                errors.add("condition_json", "条件内容（condition_json） 必须是 JSON 对象（以 { 开头）")
                condition_obj = None
    if isinstance(condition_obj, dict):
        for item in pricing_fees_service.validate_condition(condition_obj):
            errors.add("condition_json", "条件内容（condition_json） 校验未通过：" + item)
    effect_text = _trim(values, "effect_json")
    effect_obj: object = None
    if effect_text:
        try:
            effect_obj = json.loads(effect_text)
        except ValueError:
            errors.add("effect_json", "效果内容（effect_json） 不是合法 JSON")
        else:
            if not isinstance(effect_obj, dict):
                errors.add("effect_json", "效果内容（effect_json） 必须是 JSON 对象（以 { 开头）")
                effect_obj = None
    if isinstance(effect_obj, dict):
        for item in pricing_fees_service.validate_effect(effect_obj):
            errors.add("effect_json", "效果内容（effect_json） 校验未通过：" + item)
    _validate_price_time_fields(values, errors)
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_billing_plan_publish(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    item_id = _trim(values, "id")
    if item_id and not _SIMPLE_ID_RE.fullmatch(item_id):
        errors.add("id", "套餐编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = _trim(values, "provider_id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("provider_id", "服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    product_line = _trim(values, "product_line")
    if product_line and not _SIMPLE_ID_RE.fullmatch(product_line):
        errors.add("product_line", "产品线非法（只允许小写字母、数字、- _，1 到 64 字节）")
    name_text = _trim(values, "name")
    if len(name_text) > 128:
        errors.add("name", "套餐名称 最长 128 个字（现在 %d 个）" % len(name_text))
    if _control_chars(name_text):
        errors.add("name", "套餐名称 不能有控制字符")
    tier_text = _trim(values, "tier")
    if len(tier_text) > 128:
        errors.add("tier", "档位 最长 128 个字（现在 %d 个）" % len(tier_text))
    if _control_chars(tier_text):
        errors.add("tier", "档位 不能有控制字符")
    json_fields = (
        ("price_json", "价格内容（price_json）", billing_plans_service.validate_price),
        ("quotas_json", "额度池内容（quotas_json）", billing_plans_service.validate_quotas),
        ("credit_charge_json", "抵扣规则（credit_charge_json）", billing_plans_service.validate_credit_charge),
        ("rate_limits_json", "限速配置（rate_limits_json）", billing_plans_service.validate_rate_limits),
        ("overage_json", "超限配置（overage_json）", billing_plans_service.validate_overage),
        ("eligibility_json", "资格配置（eligibility_json）", billing_plans_service.validate_eligibility),
    )
    for key, label, validator in json_fields:
        text = _trim(values, key)
        if not text and partial:
            continue
        obj: object = {}
        if text:
            try:
                obj = json.loads(text)
            except ValueError:
                errors.add(key, label + " 不是合法 JSON")
                continue
            if not isinstance(obj, dict):
                errors.add(key, label + " 必须是 JSON 对象（以 { 开头）")
                continue
        for item in validator(obj):
            errors.add(key, label + " 校验未通过：" + item)
    _validate_price_time_fields(values, errors)
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_credit_pack_publish(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    item_id = _trim(values, "id")
    if item_id and not _SIMPLE_ID_RE.fullmatch(item_id):
        errors.add("id", "积分包编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    provider_id = _trim(values, "provider_id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("provider_id", "服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）")
    name_text = _trim(values, "name")
    if len(name_text) > 128:
        errors.add("name", "积分包名称 最长 128 个字（现在 %d 个）" % len(name_text))
    if _control_chars(name_text):
        errors.add("name", "积分包名称 不能有控制字符")
    pack_kind = _trim(values, "kind") or "pack"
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
        text = _trim(values, key)
        if not text and partial:
            continue
        obj: object = {}
        if text:
            try:
                obj = json.loads(text)
            except ValueError:
                errors.add(key, label + " 不是合法 JSON")
                continue
            if not isinstance(obj, dict):
                errors.add(key, label + " 必须是 JSON 对象（以 { 开头）")
                continue
        for item in validator(obj):
            errors.add(key, label + " 校验未通过：" + item)
    _validate_price_time_fields(values, errors)
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "变更说明 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_subscription_create(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    template_id = _trim(values, "template_id")
    templates, template_err = _template_catalog()
    if template_err:
        errors.add("template_id", "订阅模板不可用：" + template_err)
    else:
        by_id = {item["template_id"]: item for item in templates}
        template = by_id.get(template_id)
        if template_id and template is None:
            errors.add("template_id", "没有这个订阅模板：" + template_id)
        term = _trim(values, "term")
        if template is not None and term and term not in [item["term"] for item in template.get("terms") or []]:
            errors.add("term", "该订阅模板不支持这个周期：" + term)
    sub_id = _trim(values, "subscription_id")
    if sub_id and not _SUBSCRIPTION_ID_RE.fullmatch(sub_id):
        errors.add("subscription_id", "订阅编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    date_text = _trim(values, "date")
    if date_text and not _valid_date(date_text):
        errors.add("date", "起始日期 要是 YYYY-MM-DD")
    account_ref = _trim(values, "account_ref")
    if len(account_ref) > 128 or _control_chars(account_ref):
        errors.add("account_ref", "服务商账号标识 最长 128 个字且不能有控制字符")
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_subscription_binding(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    holding_id = _trim(values, "holding_id")
    if holding_id and not _SUBSCRIPTION_ID_RE.fullmatch(holding_id):
        errors.add("holding_id", "订阅编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    scope_value = _trim(values, "scope_value")
    if len(scope_value) > 128 or _control_chars(scope_value):
        errors.add("scope_value", "范围取值 最长 128 个字且不能有控制字符")


def _validate_subscription_cost_record(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    period = _trim(values, "period")
    if period and not subscription_cost_service.valid_period(period):
        errors.add("period", "账期 必须是 YYYY-MM")
    amount = _trim(values, "amount")
    if amount:
        micros = _decimal_to_micros(amount)
        if micros is None:
            errors.add("amount", "本期实际金额 要是非负数字（最多 6 位小数）")
        elif micros > 10 ** 12:
            errors.add("amount", "本期实际金额 超出上限（原币 1000000）")
    invoice = _text(values, "invoice_ref")
    if len(invoice) > 128:
        errors.add("invoice_ref", "对账凭证号 最长 128 个字（现在 %d 个）" % len(invoice))
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_key_create(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    owners = ("user_id", "team_id", "agent_id", "service_account")
    owner_present = any(_trim(values, name) for name in owners)
    if not partial and not owner_present:
        errors.add("user_id", "密钥必须至少给用户编号 / 团队编号 / Agent 编号之一（组织不是所有者）")
    for key in ("user_id", "team_id", "organization_id", "agent_id"):
        text = _trim(values, key)
        if text and not _SIMPLE_ID_RE.fullmatch(text):
            errors.add(key, "编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    key_id = _trim(values, "id")
    if key_id and not _SIMPLE_ID_RE.fullmatch(key_id):
        errors.add("id", "密钥编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    for key, label in (
        ("project_id", "项目编号"),
        ("application_id", "应用编号"),
        ("tool_id", "工具编号"),
    ):
        text = _trim(values, key)
        if text and not _PATH_ID_RE.fullmatch(text):
            errors.add(key, label + " 非法（1 到 64 字节，只含字母、数字和 - _ . / :）")
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "备注 最长 256 个字（现在 %d 个）" % len(note_text))
    expires_at = _trim(values, "expires_at")
    if expires_at:
        _validate_expiry_value(expires_at, errors, "expires_at", "到期时间", "留空表示永不过期")
    _validate_allowed_models(values, errors)


def _validate_key_set_expiry(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    raw = _trim(values, "expires_at")
    if not raw:
        return
    parsed = _parse_price_time(raw)
    if parsed is None:
        errors.add("expires_at", "到期时间 要是带时区的秒级 RFC 3339（留空表示永不过期）")
        return
    # 草稿预填允许回显已过期的原到期；完整提交与 op 还原校验（present_fields）仍要求晚于当前时刻。
    if not errors.partial and parsed <= datetime.now(timezone.utc):
        errors.add("expires_at", "到期时间 必须晚于当前时刻；留空表示永不过期")


def _validate_key_set_note(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    note_text = _text(values, "note")
    if len(note_text) > 256:
        errors.add("note", "备注 最长 256 个字（现在 %d 个）" % len(note_text))


def _validate_key_set_alias(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    alias_text = _text(values, "key_alias")
    if len(alias_text) > 128:
        errors.add("key_alias", "密钥别名 最长 128 字")
    if _control_chars(alias_text):
        errors.add("key_alias", "密钥别名 不能有控制字符")


def _validate_alert_channel(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    item_id = _trim(values, "id")
    if item_id and not _SIMPLE_ID_RE.fullmatch(item_id):
        errors.add("id", "渠道编号 非法（小写字母、数字、-、_，1–64）")
    kind = _trim(values, "kind")
    name = _trim(values, "name")
    if len(name) > 64:
        errors.add("name", "渠道名称 最长 64 字")
    if _control_chars(name):
        errors.add("name", "渠道名称 不能包含控制字符")
    if kind == "email":
        host = _trim(values, "host")
        if (not partial or host) and (not host or any(ch.isspace() for ch in host)):
            errors.add("host", "SMTP 主机 必填且不能含空白")
        port_text = _trim(values, "port") or "465"
        try:
            port = int(port_text)
        except ValueError:
            errors.add("port", "SMTP 端口 要是 1–65535 的整数")
        else:
            if not (1 <= port <= 65535):
                errors.add("port", "SMTP 端口 要是 1–65535 的整数")
        sender = _trim(values, "from")
        if (not partial or sender) and not EMAIL_RE.match(sender):
            errors.add("from", "发件人邮箱 格式不正确")
        ref = _trim(values, "password_ref")
        if (not partial or ref) and not _ENV_REF_RE.match(ref):
            errors.add("password_ref", "SMTP 口令环境变量名 必须是大写字母开头的环境变量名")
        for recipient in _split_csv(_text(values, "to")):
            if not EMAIL_RE.match(recipient):
                errors.add("to", "收件人邮箱 格式不正确：" + recipient)
        tls = _trim(values, "tls") or "ssl"
        if tls not in ("ssl", "starttls", "none"):
            errors.add("tls", "传输加密 只能是 ssl / starttls / none")
    elif kind in ("webhook", "feishu", "wecom"):
        ref = _trim(values, "url_ref")
        if (not partial or ref) and not _ENV_REF_RE.match(ref):
            errors.add("url_ref", "回调地址环境变量名 必须是大写字母开头的环境变量名")


def _validate_alert_rule(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    item_id = _trim(values, "id")
    if item_id and not _SIMPLE_ID_RE.fullmatch(item_id):
        errors.add("id", "规则编号 非法（小写字母、数字、-、_，1–64）")
    kind = _trim(values, "kind")
    if kind and kind not in RULE_KINDS:
        errors.add("kind", "规则类型 只能是 " + " / ".join(RULE_KINDS))
    name = _trim(values, "name")
    if len(name) > 64:
        errors.add("name", "规则名称 最长 64 字")
    if _control_chars(name):
        errors.add("name", "规则名称 不能包含控制字符")
    config_text = _trim(values, "config_json")
    if config_text:
        try:
            config = json.loads(config_text)
        except ValueError:
            errors.add("config_json", "规则配置 JSON 不是合法 JSON")
        else:
            if not isinstance(config, dict):
                errors.add("config_json", "规则配置 JSON 必须是对象")
    for recipient in _split_csv(_text(values, "recipients")):
        if not EMAIL_RE.match(recipient):
            errors.add("recipients", "收件人邮箱 格式不正确：" + recipient)
    valid_roles = {"platform_admin", "ops", "cost_admin", "internal_readonly"}
    for role in _split_csv(_text(values, "subscriber_roles")):
        if role not in valid_roles:
            errors.add("subscriber_roles", "订阅角色非法：" + role)


def _validate_alert_silence_add(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    reason = _trim(values, "reason")
    if len(reason) > 500:
        errors.add("reason", "静默理由 最长 500 字")
    if _control_chars(reason):
        errors.add("reason", "静默理由 不能包含控制字符")
    hours_text = _trim(values, "hours")
    if hours_text:
        try:
            hours = float(hours_text)
        except ValueError:
            errors.add("hours", "持续小时数 要是数字")
        else:
            if hours <= 0 or hours > 8760:
                errors.add("hours", "持续小时数 要在 0 到 8760 之间")
    for kind in _split_csv(_text(values, "kinds")):
        if kind not in RULE_KINDS:
            errors.add("kinds", "静默类型非法：" + kind)


def _validate_alert_silence_end(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    silence_id = _trim(values, "silence_id")
    if silence_id and not _SIMPLE_ID_RE.fullmatch(silence_id):
        errors.add("silence_id", "静默窗口编号 非法")


def _validate_alert_event_ack(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    event_id = _trim(values, "event_id")
    if event_id and not re.fullmatch(r"[1-9][0-9]{0,11}", event_id):
        errors.add("event_id", "告警事件编号 必须是正整数")


def _validate_cost_allocation_run(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    period = _trim(values, "period")
    if period and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        errors.add("period", "账期 格式应为 YYYY-MM（例如 2026-12）")


def _validate_model_sync(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    provider_id = _trim(values, "provider_id")
    if provider_id and not _SIMPLE_ID_RE.fullmatch(provider_id):
        errors.add("provider_id", "接入方编号 非法")


_MAX_ALLOWED_MODELS = 16


def _validate_allowed_models(values: dict, errors: _Errors, *, field: str = "allowed_models", label: str = "可用模型") -> None:
    """密钥可用模型名单：中英文逗号分隔、逐项去空白；* 表示不限，其余须是模型组名；最多 16 项，重复项指名拒绝。"""
    parts = _split_csv(_text(values, field))
    if not parts:
        return
    if len(parts) > _MAX_ALLOWED_MODELS:
        errors.add(field, f"{label} 最多 {_MAX_ALLOWED_MODELS} 项（现在 {len(parts)} 项）")
    seen: set[str] = set()
    for item in parts:
        if item in seen:
            errors.add(field, f"{label} 有重复项：{item}")
        seen.add(item)
    for item in parts:
        if item != "*" and not _PATH_ID_RE.fullmatch(item):
            errors.add(field, f"{label} 里有非法名称：{item}")


def _validate_key_set_allowed_models(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    _validate_allowed_models(values, errors)


def _validate_team_member_scope_id(scope_kind: str, scope_id: str, errors: _Errors, *, partial: bool) -> None:
    # 从原始 op 还原的预览校验（present_fields）交给 validate_v12_ops 统一报 change_document_rejected；
    # 表单值与草稿在这里按同一格式拒绝。
    if partial:
        return
    if scope_kind == "team_member" and scope_id and not _TEAM_MEMBER_SCOPE_ID_RE.fullmatch(scope_id):
        errors.add(
            "scope_id",
            "团队成员范围的范围对象编号必须填「团队编号:用户编号」（team_id:user_id）：" + scope_id,
        )


def _validate_quota_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    scope_kind = _trim(values, "scope_kind")
    if scope_kind and scope_kind not in ("org", "team", "team_member", "project", "user", "key", "agent"):
        errors.add("scope_kind", "范围类型 只能是 org / team / team_member / project / user / key / agent")
    scope_id = _trim(values, "scope_id")
    if scope_id and len(scope_id) > 64:
        errors.add("scope_id", "范围对象编号 最长 64 个字")
    _validate_team_member_scope_id(scope_kind, scope_id, errors, partial=partial)

    legacy_amount = _trim(values, "max_amount_micros")
    if legacy_amount:
        errors.add(
            "max_amount_micros",
            "金额上限字段已改为 max_amount（美元文本，最多 6 位小数），不再接受 max_amount_micros",
        )
    amount_text = _trim(values, "max_amount")
    if amount_text:
        if amount_text in ("-1", "0"):
            pass
        elif not re.fullmatch(r"\d+(?:\.\d{1,6})?", amount_text):
            errors.add("max_amount", "金额上限要是美元数字，最多 6 位小数（留空继承 / 0 禁止 / -1 不限）")
        else:
            whole_text, _, frac_text = amount_text.partition(".")
            micros = int(whole_text) * 1_000_000 + int((frac_text or "").ljust(6, "0"))
            if micros > 9_007_199_254_740_991:
                errors.add("max_amount", "金额上限超出可表示范围（美元，最多 6 位小数）")
    for key, label in (
        ("max_tokens", "令牌上限"),
        ("max_requests", "请求上限"),
        ("rpm", "每分钟请求数"),
        ("tpm", "每分钟令牌数"),
        ("concurrency", "并发上限"),
    ):
        text = _trim(values, key)
        if not text:
            continue
        if not re.fullmatch(r"-?\d+", text):
            errors.add(key, label + " 要是整数（留空继承 / 0 禁止 / -1 不限）")
            continue
        number = int(text)
        if number < -1 or number > 9_007_199_254_740_991:
            errors.add(key, label + " 只能是 -1（不限）、0（禁止）或正整数（不超过安全整数上限）")
    reason = _text(values, "reason")
    if len(reason) > 256:
        errors.add("reason", "理由 最长 256 个字（现在 %d 个）" % len(reason))


def _validate_quota_remove(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    scope_kind = _trim(values, "scope_kind")
    if scope_kind and scope_kind not in ("org", "team", "team_member", "project", "user", "key", "agent"):
        errors.add("scope_kind", "范围类型 只能是 org / team / team_member / project / user / key / agent")
    scope_id = _trim(values, "scope_id")
    if scope_id and len(scope_id) > 64:
        errors.add("scope_id", "范围对象编号 最长 64 个字")
    _validate_team_member_scope_id(scope_kind, scope_id, errors, partial=partial)


def _validate_model_group_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    group_id = _trim(values, "id")
    if group_id and not _PATH_ID_RE.fullmatch(group_id):
        errors.add("id", "模型组名 非法（1 到 64 字节）")
    description = _text(values, "description")
    if len(description) > 512:
        errors.add("description", "简介 最长 512 字")
    if _control_chars(description):
        errors.add("description", "简介 不能有控制字符")
    for key, label in (
        ("sort_order", "排序值"),
        ("default_context_window", "默认上下文窗口"),
        ("default_max_output_tokens", "默认输出上限"),
    ):
        text = _trim(values, key)
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            errors.add(key, label + " 要是整数")
            continue
        if number < 0:
            errors.add(key, label + " 不能是负数")
    for org in _split_csv(_text(values, "visible_orgs")):
        if not _SIMPLE_ID_RE.fullmatch(org):
            errors.add("visible_orgs", "可见组织 编号非法（只允许小写字母、数字、- _，1 到 64 字节）")
    if _trim(values, "visibility_mode") == "selected" and not _split_csv(_text(values, "visible_orgs")):
        errors.add("visible_orgs", "可见性 为仅选定组织时，可见组织至少填一个")


def _validate_user_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    user_id = _trim(values, "id")
    if user_id and not _SIMPLE_ID_RE.fullmatch(user_id):
        errors.add("id", "用户编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    login_name = _trim(values, "login_name")
    if len(login_name) > 128:
        errors.add("login_name", "登录名 最长 128 字")
    if any(ch.isspace() for ch in login_name) or _control_chars(login_name):
        errors.add("login_name", "登录名 不能有空白或控制字符")
    display_name = _trim(values, "display_name")
    if len(display_name) > 64:
        errors.add("display_name", "展示名 最长 64 个字")
    if _control_chars(display_name):
        errors.add("display_name", "展示名 不能有控制字符")
    # 启停口径唯一（#137）：只有 status=active 才能启用；缺省按网关默认值（enabled=true / status=active）判。
    status = _trim(values, "status") or "active"
    raw_enabled = _trim(values, "enabled").lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        enabled = None
    if enabled is not None and status in ("active", "invited", "disabled"):
        if enabled != (status == "active"):
            errors.add(
                "enabled",
                "启用与状态不一致：只有状态为 active（启用中）时才能启用，invited（待激活）/ disabled（已停用）不能启用。请把启用与状态改成一致",
            )


def _validate_org_member_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    for key, label in (("user_id", "用户编号"), ("organization_id", "组织编号")):
        text = _trim(values, key)
        if text and not _SIMPLE_ID_RE.fullmatch(text):
            errors.add(key, label + " 非法（只允许小写字母、数字、- _，1 到 64 字节）")


def _validate_team_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    team_id = _trim(values, "id")
    if team_id and not _SIMPLE_ID_RE.fullmatch(team_id):
        errors.add("id", "团队编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    org_id = _trim(values, "organization_id")
    if org_id and not _SIMPLE_ID_RE.fullmatch(org_id):
        errors.add("organization_id", "所属组织编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    for key, label in (("name", "展示名"), ("team_alias", "别名")):
        text = _trim(values, key)
        if len(text) > 64:
            errors.add(key, label + " 最长 64 个字")
        if _control_chars(text):
            errors.add(key, label + " 不能有控制字符")
    description = _text(values, "description")
    if len(description) > 512:
        errors.add("description", "简介 最长 512 字")
    for item in _split_csv(_text(values, "models")):
        if not _PATH_ID_RE.fullmatch(item):
            errors.add("models", "可用模型名称非法：" + item)


def _validate_team_member_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    for key, label in (("team_id", "团队编号"), ("user_id", "用户编号")):
        text = _trim(values, key)
        if text and not _SIMPLE_ID_RE.fullmatch(text):
            errors.add(key, label + " 非法（只允许小写字母、数字、- _，1 到 64 字节）")


def _validate_project_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    project_id = _trim(values, "id")
    if project_id and not _SIMPLE_ID_RE.fullmatch(project_id):
        errors.add("id", "项目编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    team_id = _trim(values, "team_id")
    if team_id and not _SIMPLE_ID_RE.fullmatch(team_id):
        errors.add("team_id", "所属团队编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    for key, label in (("name", "展示名"), ("project_alias", "别名")):
        text = _trim(values, key)
        if len(text) > 64:
            errors.add(key, label + " 最长 64 个字")
        if _control_chars(text):
            errors.add(key, label + " 不能有控制字符")
    description = _text(values, "description")
    if len(description) > 512:
        errors.add("description", "简介 最长 512 字")
    for item in _split_csv(_text(values, "models")):
        if not _PATH_ID_RE.fullmatch(item):
            errors.add("models", "可用模型名称非法：" + item)


def _validate_agent_upsert(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    agent_id = _trim(values, "id")
    if agent_id and not _SIMPLE_ID_RE.fullmatch(agent_id):
        errors.add("id", "Agent 编号 非法（只允许小写字母、数字、- _，1 到 64 字节）")
    name = _trim(values, "name")
    if len(name) > 64:
        errors.add("name", "名称 最长 64 个字")
    if _control_chars(name):
        errors.add("name", "名称 不能有控制字符")


def _validate_account_create(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    login_name = _trim(values, "login_name")
    if len(login_name) > 128:
        errors.add("login_name", "登录名 最长 128 字")
    if any(ch.isspace() for ch in login_name) or _control_chars(login_name):
        errors.add("login_name", "登录名 不能有空白或控制字符")
    display_name = _trim(values, "display_name")
    if len(display_name) > 64:
        errors.add("display_name", "展示名 最长 64 个字")
    if _control_chars(display_name):
        errors.add("display_name", "展示名 不能有控制字符")


def _validate_account_id(values: dict, errors: _Errors, *, partial: bool = False) -> None:
    account_id = _trim(values, "id")
    if account_id and (len(account_id) > 64 or any(ch.isspace() for ch in account_id) or _control_chars(account_id)):
        errors.add("id", "账号编号 非法")


KIND_VALIDATORS = {
    "org_upsert": _validate_org_upsert,
    "org_disable": lambda values, errors, *, partial=False: _validate_simple_id("org_disable", values, errors, label="组织编号"),
    "org_delete": lambda values, errors, *, partial=False: _validate_simple_id("org_delete", values, errors, label="组织编号"),
    "dictionary_upsert": _validate_dictionary,
    "dictionary_disable": lambda values, errors, *, partial=False: _validate_simple_id("dictionary_disable", values, errors, field="id", label="条目编号", pattern=_PATH_ID_RE),
    "price_publish": _validate_price_publish,
    "provider_upsert": _validate_provider_upsert,
    "provider_set_secret": _validate_provider_set_secret,
    "provider_disable": lambda values, errors, *, partial=False: _validate_simple_id("provider_disable", values, errors, label="接入方编号"),
    "endpoint_upsert": _validate_endpoint_upsert,
    "endpoint_disable": lambda values, errors, *, partial=False: _validate_simple_id("endpoint_disable", values, errors, label="接入点编号"),
    "key_create": _validate_key_create,
    "key_revoke": lambda values, errors, *, partial=False: _validate_simple_id("key_revoke", values, errors, label="密钥编号"),
    "key_rotate": _validate_key_rotate,
    "reload": lambda values, errors, *, partial=False: None,
    "setting_upsert": _validate_setting_upsert,
    "routing_policy_update": _validate_routing_policy_update,
    "mcp_policy_update": _validate_mcp_policy_update,
    "mcp_credential_set": _validate_mcp_credential_set,
    "mcp_credential_remove": _validate_mcp_credential_remove,
    "account_create": _validate_account_create,
    "account_disable": _validate_account_id,
    "account_enable": _validate_account_id,
    "account_role": _validate_account_id,
    "account_invite": _validate_account_id,
    "account_reset_password": _validate_account_id,
    "backup": lambda values, errors, *, partial=False: None,
    "price_rule_publish": _validate_price_rule_publish,
    "provider_fee_publish": _validate_provider_fee_publish,
    "billing_plan_publish": _validate_billing_plan_publish,
    "subscription_create": _validate_subscription_create,
    "subscription_binding_upsert": _validate_subscription_binding,
    "subscription_binding_remove": _validate_subscription_binding,
    "subscription_cost_record": _validate_subscription_cost_record,
    "credit_pack_publish": _validate_credit_pack_publish,
    "tracking_proposal_ignore": _validate_tracking_proposal,
    "tracking_proposal_reject": _validate_tracking_proposal,
    "tracking_run": _validate_tracking_run,
    "quota_upsert": _validate_quota_upsert,
    "quota_remove": _validate_quota_remove,
    "model_group_upsert": _validate_model_group_upsert,
    "key_set_allowed_models": _validate_key_set_allowed_models,
    "user_upsert": _validate_user_upsert,
    "user_disable": lambda values, errors, *, partial=False: _validate_simple_id("user_disable", values, errors, label="用户编号"),
    "user_enable": lambda values, errors, *, partial=False: _validate_simple_id("user_enable", values, errors, label="用户编号"),
    "user_delete": lambda values, errors, *, partial=False: _validate_simple_id("user_delete", values, errors, label="用户编号"),
    "org_member_upsert": _validate_org_member_upsert,
    "org_member_remove": _validate_org_member_upsert,
    "team_upsert": _validate_team_upsert,
    "team_disable": lambda values, errors, *, partial=False: _validate_simple_id("team_disable", values, errors, label="团队编号"),
    "team_enable": lambda values, errors, *, partial=False: _validate_simple_id("team_enable", values, errors, label="团队编号"),
    "team_delete": lambda values, errors, *, partial=False: _validate_simple_id("team_delete", values, errors, label="团队编号"),
    "team_member_upsert": _validate_team_member_upsert,
    "team_member_remove": _validate_team_member_upsert,
    "project_upsert": _validate_project_upsert,
    "project_disable": lambda values, errors, *, partial=False: _validate_simple_id("project_disable", values, errors, label="项目编号"),
    "project_delete": lambda values, errors, *, partial=False: _validate_simple_id("project_delete", values, errors, label="项目编号"),
    "agent_upsert": _validate_agent_upsert,
    "agent_disable": lambda values, errors, *, partial=False: _validate_simple_id("agent_disable", values, errors, label="Agent 编号"),
    "agent_enable": lambda values, errors, *, partial=False: _validate_simple_id("agent_enable", values, errors, label="Agent 编号"),
    "key_set_note": _validate_key_set_note,
    "key_set_alias": _validate_key_set_alias,
    "key_block": lambda values, errors, *, partial=False: _validate_simple_id("key_block", values, errors, label="密钥编号"),
    "key_unblock": lambda values, errors, *, partial=False: _validate_simple_id("key_unblock", values, errors, label="密钥编号"),
    "key_delete": lambda values, errors, *, partial=False: _validate_simple_id("key_delete", values, errors, label="密钥编号"),
    "model_alias_upsert": _validate_model_alias_upsert,
    "endpoint_price_binding_upsert": _validate_endpoint_price_binding_upsert,
    "endpoint_price_binding_remove": _validate_endpoint_price_binding_remove,
    "key_set_expiry": _validate_key_set_expiry,
    "subscription_lifecycle_run": lambda values, errors, *, partial=False: None,
    "cost_allocation_run": _validate_cost_allocation_run,
    "model_sync": _validate_model_sync,
    "alert_channel_upsert": _validate_alert_channel,
    "alert_rule_upsert": _validate_alert_rule,
    "alert_silence_add": _validate_alert_silence_add,
    "alert_silence_end": _validate_alert_silence_end,
    "alert_event_ack": _validate_alert_event_ack,
    "alert_evaluate": lambda values, errors, *, partial=False: None,
}



def validate_detailed(
    kind: str,
    values: object,
    write_kinds: dict,
    *,
    partial: bool = False,
    present_fields: set[str] | None = None,
) -> list[dict]:
    """完整字段校验，返回带 field / label / message 的结构化错误。"""
    meta = write_kinds.get(kind)
    if meta is None:
        return [{
            "field": "kind",
            "label": "写操作类型",
            "message": "没有这种写操作：" + str(kind),
        }]
    normalized = normalize_values(meta, values)
    errors = _Errors(meta, partial=partial, present_fields=present_fields)
    _field_errors(meta, normalized, errors)
    handler = KIND_VALIDATORS.get(kind)
    if handler is not None:
        # op 字段还原校验（present_fields）下不要求未出现字段的必填，交给执行层既有校验；
        # 草稿（partial）与完整提交共用同一套字段规则。
        handler_partial = partial or present_fields is not None
        handler(normalized, errors, partial=handler_partial)
    return errors.items


def validate_values(kind: str, values: dict, write_kinds: dict, *, partial: bool = False) -> list[str]:
    """旧接口：返回中文字符串列表（供 propose 与历史调用兼容）。"""
    return [item["message"] for item in validate_detailed(kind, values, write_kinds, partial=partial)]
