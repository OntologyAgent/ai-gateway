"""上游跟踪来源与范围（M15.1 / M15.2 / WP5A）。

- 模板数据源解析：`data_sources` 字段可选，老模板缺字段按空列表处理；
  每条来源可带 `priority`（0–10000，默认 0），列表按 priority 大的在前、同值按 source_id 排序。
- 模板同步计划：模板有、库里无则插入；用户覆盖 / 自定义不覆盖；模板删除不物理删，
  将未覆盖的来源置为停用。
- 跟踪范围：接入方启用 + 至少一个启用接入点 + 未被显式关闭。
"""

from __future__ import annotations

import re
from typing import Any

from server.tracking import common
from server.tracking.fetcher import FetchError, validate_url

SOURCE_KINDS = ("price", "model", "product", "changelog")
SOURCE_PRIORITY_MIN = 0
SOURCE_PRIORITY_MAX = 10000
SOURCE_PRIORITY_DEFAULT = 0
MAX_SOURCES_PER_PROVIDER = 32
MAX_SOURCE_ID_CHARS = 64
MAX_URL_CHARS = 2048
MAX_LABEL_CHARS = 128
MAX_HINT_CHARS = 500
_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ALLOWED_FIELDS = frozenset(
    {"source_id", "kind", "url", "label", "extract_hint", "enabled_by_default", "priority"}
)


class SourceValidationError(Exception):
    """来源配置不合法。"""


def validate_source_fields(source: Any, *, allow_loopback: bool = False) -> list[str]:
    """校验单条来源配置；返回错误列表（空列表表示通过）。"""
    if not isinstance(source, dict):
        return ["数据源必须是 JSON 对象"]
    errors: list[str] = []
    source_id = source.get("source_id")
    if not isinstance(source_id, str) or not _SOURCE_ID_RE.match(source_id):
        errors.append("source_id 非法（小写字母或数字开头，只含小写字母、数字、- _，最长 64）")
    kind = source.get("kind")
    if not isinstance(kind, str) or kind not in SOURCE_KINDS:
        errors.append("kind 只能是 " + " / ".join(SOURCE_KINDS))
    url = source.get("url")
    if not isinstance(url, str):
        errors.append("url 必须是字符串")
    else:
        try:
            validate_url(url, allow_loopback=allow_loopback)
        except FetchError as exc:
            errors.append("url 校验未通过：" + exc.detail)
    label = source.get("label")
    if not isinstance(label, str) or not label.strip():
        errors.append("label 必填且必须是非空字符串")
    elif len(label.strip()) > MAX_LABEL_CHARS or common.has_control(label):
        errors.append(f"label 最长 {MAX_LABEL_CHARS} 字且不能有控制字符")
    extract_hint = source.get("extract_hint")
    if extract_hint is not None:
        if not isinstance(extract_hint, str):
            errors.append("extract_hint 必须是字符串")
        elif len(extract_hint) > MAX_HINT_CHARS or common.has_control(extract_hint):
            errors.append(f"extract_hint 最长 {MAX_HINT_CHARS} 字且不能有控制字符")
    enabled = source.get("enabled_by_default")
    if enabled is not None and not isinstance(enabled, bool):
        errors.append("enabled_by_default 必须是布尔值")
    priority = source.get("priority")
    if priority is not None:
        if (
            isinstance(priority, bool)
            or not isinstance(priority, int)
            or not SOURCE_PRIORITY_MIN <= priority <= SOURCE_PRIORITY_MAX
        ):
            errors.append(
                f"priority 必须是 {SOURCE_PRIORITY_MIN}–{SOURCE_PRIORITY_MAX} 的整数"
            )
    return errors


def _priority_of(source: dict[str, Any]) -> int:
    """取来源的 priority；缺省或非法（调用方已校验）按默认 0。"""
    value = source.get("priority")
    if isinstance(value, bool) or not isinstance(value, int):
        return SOURCE_PRIORITY_DEFAULT
    return value


def sort_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """来源列表排序（M15.1）：priority 大的在前，同值按 source_id 升序。"""
    return sorted(
        sources,
        key=lambda item: (-_priority_of(item), str(item.get("source_id") or "")),
    )


def normalize_source(source: dict[str, Any], *, allow_loopback: bool = False) -> dict[str, Any]:
    """校验并归一化单条来源；失败抛 SourceValidationError。"""
    errors = validate_source_fields(source, allow_loopback=allow_loopback)
    if errors:
        raise SourceValidationError("；".join(errors))
    return {
        "source_id": str(source["source_id"]).strip(),
        "kind": str(source["kind"]),
        "url": str(source["url"]).strip(),
        "label": str(source.get("label") or "").strip(),
        "extract_hint": str(source.get("extract_hint") or "").strip(),
        "enabled_by_default": True if source.get("enabled_by_default") is None else bool(source.get("enabled_by_default")),
        "priority": _priority_of(source),
    }


def parse_template_sources(preset: Any, *, allow_loopback: bool = False) -> list[dict[str, Any]]:
    """解析接入方模板里的 `data_sources`；老模板缺字段返回空列表。"""
    if not isinstance(preset, dict):
        raise SourceValidationError("接入方模板必须是 JSON 对象")
    raw = preset.get("data_sources")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SourceValidationError("data_sources 必须是数组")
    if len(raw) > MAX_SOURCES_PER_PROVIDER:
        raise SourceValidationError(f"data_sources 最多 {MAX_SOURCES_PER_PROVIDER} 条")
    normalized: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        item_errors = validate_source_fields(item, allow_loopback=allow_loopback)
        if item_errors:
            problems.extend(f"data_sources[{index}]：{err}" for err in item_errors)
            continue
        item_id = str(item.get("source_id")).strip()
        if item_id in seen:
            problems.append(f"data_sources[{index}]：source_id 重复：{item_id}")
            continue
        seen.add(item_id)
        normalized.append(normalize_source(item, allow_loopback=allow_loopback))
    if problems:
        raise SourceValidationError("；".join(problems))
    return sort_sources(normalized)


def validate_template_sources(preset: Any, *, allow_loopback: bool = False) -> list[str]:
    """模板数据源校验的错误列表版本（供测试与管理面校验复用）。"""
    try:
        parse_template_sources(preset, allow_loopback=allow_loopback)
    except SourceValidationError as exc:
        return [item for item in str(exc).split("；") if item]
    return []


def plan_source_sync(
    existing_rows: list[dict[str, Any]],
    template_sources: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """计算模板同步动作：insert / update / disable。

    - 模板有、库里无：insert（enabled 取 enabled_by_default）。
    - 模板有、库里是未覆盖的模板来源：字段变化则 update（不碰启用状态）。
    - 用户覆盖或自定义来源：跳过，不覆盖。
    - 模板删除：未覆盖的模板来源 disable（不删行）；自定义/覆盖跳过。
    """
    existing = {str(row.get("source_id")): row for row in existing_rows if isinstance(row, dict)}
    template_ids = {str(source["source_id"]) for source in template_sources}
    actions: dict[str, list[dict[str, Any]]] = {"insert": [], "update": [], "disable": []}
    for source in template_sources:
        source_id = str(source["source_id"])
        row = existing.get(source_id)
        if row is None:
            actions["insert"].append({**source, "priority": _priority_of(source)})
            continue
        origin = str(row.get("origin") or "template")
        overridden = bool(row.get("template_overridden"))
        if origin == "custom" or overridden:
            continue
        changed = any(
            str(row.get(field) or "") != str(source.get(field) or "")
            for field in ("kind", "url", "label", "extract_hint")
        )
        # 管理库 tracking_sources 目前没有 priority 列：只有现有行本身带这个字段时才比较，
        # 否则无列的老库每次同步都会把非零优先级的模板来源误报成「已变更」。
        if "priority" in row and _priority_of(row) != _priority_of(source):
            changed = True
        if changed:
            actions["update"].append(
                {
                    "source_id": source_id,
                    "kind": source["kind"],
                    "url": source["url"],
                    "label": source["label"],
                    "extract_hint": source["extract_hint"],
                    "priority": _priority_of(source),
                }
            )
    for source_id, row in existing.items():
        if source_id in template_ids:
            continue
        origin = str(row.get("origin") or "template")
        if origin == "custom" or bool(row.get("template_overridden")):
            continue
        if bool(row.get("enabled")):
            actions["disable"].append({"source_id": source_id})
    return actions


def provider_tracking_scope(
    provider: dict[str, Any], enabled_endpoint_count: int, explicit_enabled: bool | int | None
) -> bool:
    """当前接入方是否进入跟踪任务。

    停用接入方或没有启用接入点时不抓取；显式关闭也不抓取。显式开启只在接入方本身可用时生效。
    """
    if not bool(provider.get("enabled")):
        return False
    if int(enabled_endpoint_count) <= 0:
        return False
    if explicit_enabled is not None:
        return bool(explicit_enabled)
    return True


def scope_status_label(
    provider: dict[str, Any], enabled_endpoint_count: int, explicit_enabled: bool | int | None
) -> str:
    """给页面/接口用的跟踪范围状态说明（纯函数）。"""
    if explicit_enabled is not None and not bool(explicit_enabled):
        return "explicit_off"
    if not bool(provider.get("enabled")):
        return "provider_disabled"
    if int(enabled_endpoint_count) <= 0:
        return "no_enabled_endpoints"
    if explicit_enabled is not None:
        return "explicit_on"
    return "default_on"


def select_active_providers(
    registry_rows: list[dict[str, Any]], explicit_flags: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """从登记库接入方与显式开关中选出进入任务的接入方列表。"""
    selected: list[dict[str, Any]] = []
    for provider in registry_rows:
        provider_id = str(provider.get("provider_id") or provider.get("id") or "")
        if not provider_id:
            continue
        flag = explicit_flags.get(provider_id) or {}
        explicit = flag.get("enabled") if flag else None
        if provider_tracking_scope(provider, int(provider.get("enabled_endpoints") or 0), explicit):
            selected.append({**provider, "provider_id": provider_id})
    return selected
