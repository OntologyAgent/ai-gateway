"""管理面上游余额 / 额度查询（V1.6.2 M2.6）：单查、批量、历史与最新摘要。

管理面不持有、不解密接入方密钥：上游请求交给网关（`POST /admin/providers/{id}/balance`），
这里负责参数校验、只读登记库确认接入方、模板能力判定、受控批量并发、调用网关与历史快照
读写。响应与日志不带上游地址、原始正文或密钥。
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from server.system import balance_history, gateway_presets

PROVIDER_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

GATEWAY_TIMEOUT = 20.0
BATCH_CONCURRENCY = 4
BATCH_MAX_ITEMS = 100
BATCH_ITEM_TIMEOUT = 20.0

# 与页面（src/lib/providerBalance.ts）同口径的自动刷新规则。
AUTO_REFRESH_STALE_MS = 5 * 60 * 1000
AUTO_REFRESH_CHUNK_SIZE = BATCH_MAX_ITEMS
AUTO_REFRESH_SUPPORT = ("supported", "experimental")

ENVELOPE_FIELDS = (
    "provider_id", "preset_id", "ok", "status", "adapter", "parser_version",
    "experimental", "fetched_at", "cached", "balance", "quota", "reason",
    "error", "upstream_status",
)

ERROR_TEXT = {
    "invalid_provider_id": "接入方编号只能用 1-64 位小写字母、数字、- 和 _",
    "invalid_provider_ids": "接入方编号列表不合法：需为 1-100 个合法编号",
    "invalid_history_query": "历史查询参数不合法：range 仅支持 7d / 30d / 90d，limit 为 1-500",
    "invalid_request": "请求体不是合法 JSON 对象或 refresh 不是布尔值",
    "registry_not_configured": "管理面没有接登记库",
    "registry_unreadable": "登记库读不了",
    "provider_not_found": "没有这个接入方",
    "admin_token_not_configured": "管理面没配置网关令牌",
    "admin_surface_disabled": "网关管理面未启用",
    "gateway_auth_failed": "网关拒绝了管理面令牌",
    "gateway_unreachable": "网关不可达",
    "gateway_invalid_json": "网关返回格式不对",
    "gateway_http_error": "网关返回错误",
    "balance_history_not_ready": "历史快照表还没准备好",
    "credential_unavailable": "凭证不可用：确认密钥已入库，且网关总钥匙配置正确",
    "balance_unreachable": "上游余额接口连不上",
    "balance_timeout": "上游余额接口超时",
    "balance_http_error": "上游余额接口返回错误",
    "balance_response_too_large": "上游余额响应过大",
    "balance_invalid_json": "上游余额接口返回的不是 JSON",
    "balance_parse_failed": "上游余额响应解析失败",
    "balance_config_invalid": "余额查询模板配置不合法",
    "balance_error": "上游余额查询失败",
    "gateway_endpoint_missing": "网关版本较旧，还没有余额查询接口",
    "presets_unavailable": "暂时读不到网关模板目录",
    "no_adapter": "这个模板没有声明余额能力",
    "unknown_preset": "接入方模板不存在",
    "no_active_plan": "当前没有有效套餐",
    "requires_admin_key": "需要管理员密钥才能查询",
    "requires_cloud_credentials": "需要云账号凭证才能查询",
    "no_public_api": "上游没有公开余额接口",
    "inference_key_not_accepted": "推理密钥不能查询余额",
    "custom_required": "自定义接入方需要自行实现余额查询",
    "unsupported": "模板声明不支持余额查询",
    "forbidden": "没有权限查询上游余额",
    "unauthorized": "会话已失效，请重新登录",
}

# 与页面（src/lib/providerBalance.ts）同口径的原因、支持状态与窗口状态文案。
UNSUPPORTED_REASON_TEXT = {
    "unknown_preset": "接入方模板不存在",
    "no_adapter": "这个模板没有声明余额能力",
    "no_public_api": "上游没有公开余额接口",
    "requires_admin_key": "需要管理员密钥才能查询",
    "requires_cloud_credentials": "需要云账号凭证才能查询",
    "inference_key_not_accepted": "推理密钥不能查询余额",
    "custom_required": "自定义接入方需要自行实现余额查询",
    "no_active_plan": "当前没有有效套餐",
    "gateway_endpoint_missing": "网关版本较旧，还没有余额查询接口",
    "presets_unavailable": "暂时读不到网关模板目录",
    "unsupported": "模板声明不支持余额查询",
}

SUPPORT_TEXT = {
    "supported": "支持",
    "experimental": "实验性支持",
    "unsupported": "不支持",
    "unknown": "能力未知",
}

POOL_STATE_TEXT = {
    "ok": "正常",
    "high": "偏高",
    "exhausted": "已用尽",
    "unlimited": "无限",
    "unknown": "未知",
}

# 这些错误来自管理面到网关的链路或登记配置，不是上游余额结果，不写入历史快照
NON_RECORDABLE_ERRORS = frozenset({
    "gateway_unreachable",
    "gateway_invalid_json",
    "gateway_http_error",
    "gateway_auth_failed",
    "admin_token_not_configured",
    "admin_surface_disabled",
    "gateway_endpoint_missing",
    "provider_not_found",
    "registry_not_configured",
    "registry_unreadable",
})

_LOGGER = logging.getLogger("aigateway.admin")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def support_label(support: Any) -> str:
    if not isinstance(support, str) or not support:
        return "能力未知"
    return SUPPORT_TEXT.get(support, support)


def unsupported_reason_text(code: Any) -> str:
    key = code.strip() if isinstance(code, str) else ""
    if key and key in UNSUPPORTED_REASON_TEXT:
        return UNSUPPORTED_REASON_TEXT[key]
    if key and key in ERROR_TEXT:
        return ERROR_TEXT[key]
    if key:
        return "不支持查询上游余额（%s）" % key
    return "不支持查询上游余额"


def error_text(code: Any, upstream_status: Any = None) -> str:
    key = code.strip() if isinstance(code, str) else ""
    status = _safe_int(upstream_status)
    if key == "balance_http_error" and status is not None:
        return "上游余额接口返回错误（HTTP %d）" % status
    if key and key in ERROR_TEXT:
        return ERROR_TEXT[key]
    if key:
        return "余额查询失败（%s）" % key
    if status is not None:
        return "余额查询失败（HTTP %d）" % status
    return "余额查询失败"


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.strip():
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _clamp_percent(value: Any) -> int | float | None:
    number = _finite_number(value)
    if number is None:
        return None
    clamped = min(100.0, max(0.0, number))
    rounded = math.floor(clamped * 10 + 0.5) / 10
    return int(rounded) if rounded == int(rounded) else rounded


def format_percent(value: Any) -> str:
    clamped = _clamp_percent(value)
    if clamped is None:
        return "—"
    if clamped == int(clamped):
        return "%d%%" % int(clamped)
    return "%.1f%%" % clamped


def pool_window_label(window: Any) -> str:
    raw = window.strip() if isinstance(window, str) else ""
    key = raw.lower()
    if not key:
        return "额度"
    if key in ("5h", "5_hour", "5_hours"):
        return "5h"
    if key in ("weekly", "week", "7d"):
        return "周"
    if key in ("daily", "day", "24h"):
        return "日"
    if key in ("monthly", "month"):
        return "月"
    if key in ("month_total", "monthly_total"):
        return "月总额度"
    if key in ("month_code", "monthly_code"):
        return "月编程额度"
    if key in ("hourly", "1h"):
        return "小时"
    return raw


def pool_used_percent(pool: Any) -> int | float | None:
    if not isinstance(pool, dict):
        return None
    unit = str(pool.get("unit") or "").strip().lower()
    used = _finite_number(pool.get("used"))
    remaining = _finite_number(pool.get("remaining"))
    limit = _finite_number(pool.get("limit"))
    if unit == "%":
        if used is not None:
            return _clamp_percent(used)
        if remaining is not None:
            return _clamp_percent(100 - remaining)
        return None
    if used is not None and limit is not None and limit > 0:
        return _clamp_percent(used / limit * 100)
    if used is not None and remaining is not None:
        total = used + remaining
        if total > 0:
            return _clamp_percent(used / total * 100)
    if remaining is not None and limit is not None and limit > 0:
        return _clamp_percent(100 - remaining / limit * 100)
    return None


def pool_remaining_percent(pool: Any) -> int | float | None:
    if not isinstance(pool, dict):
        return None
    unit = str(pool.get("unit") or "").strip().lower()
    used = _finite_number(pool.get("used"))
    remaining = _finite_number(pool.get("remaining"))
    limit = _finite_number(pool.get("limit"))
    if unit == "%":
        if remaining is not None:
            return _clamp_percent(remaining)
        if used is not None:
            return _clamp_percent(100 - used)
        return None
    if remaining is not None and limit is not None and limit > 0:
        return _clamp_percent(remaining / limit * 100)
    if used is not None and remaining is not None:
        total = used + remaining
        if total > 0:
            return _clamp_percent(remaining / total * 100)
    used_percent = pool_used_percent(pool)
    return None if used_percent is None else _clamp_percent(100 - used_percent)


def pool_state(pool: Any) -> str:
    if not isinstance(pool, dict):
        return "unknown"
    if pool.get("unlimited") is True:
        return "unlimited"
    remaining = _finite_number(pool.get("remaining"))
    used = pool_used_percent(pool)
    if remaining is not None and remaining <= 0:
        return "exhausted"
    if used is not None and used >= 100:
        return "exhausted"
    if pool.get("state") == "exhausted":
        return "exhausted"
    if used is not None and used >= 80:
        return "high"
    if used is None:
        return "unknown"
    return "ok"


def pool_reset_text(pool: Any) -> str:
    if not isinstance(pool, dict):
        return "重置时间未知"
    if pool.get("unlimited") is True:
        return "不设重置"
    reset_at = pool.get("reset_at")
    if isinstance(reset_at, str) and reset_at.strip():
        return reset_at.strip()
    return "重置时间未知"


def derive_quota_windows(pools: Any) -> list[dict[str, Any]]:
    """按白名单原始字段生成对话与 A2UI 共用的额度窗口派生字段。"""
    windows: list[dict[str, Any]] = []
    for pool in pools if isinstance(pools, list) else []:
        if not isinstance(pool, dict):
            continue
        item = {
            field: pool[field]
            for field in balance_history.QUOTA_POOL_FIELDS
            if field in pool
        }
        item["window_label"] = pool_window_label(pool.get("window"))
        item["used_percent"] = pool_used_percent(pool)
        item["remaining_percent"] = pool_remaining_percent(pool)
        item["state_text"] = POOL_STATE_TEXT[pool_state(pool)]
        item["reset_text"] = pool_reset_text(pool)
        windows.append(item)
    return windows


# ─── 与页面同口径的单接入方摘要、关注项与概览聚合（#187） ──────────────────

SUMMARY_STATUS_TEXT = {"never": "未查询", "ok": "已查询", "error": "查询失败", "unsupported": "不支持"}
ATTENTION_SEVERITY = {"error": 0, "zero_balance": 1, "quota_high": 2}
ATTENTION_REASON_TEXT = {"error": "查询失败", "zero_balance": "余额不足", "quota_high": "额度偏高"}

_DECIMAL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def _currency_prefix(currency: Any) -> str:
    code = currency.strip().upper() if isinstance(currency, str) else ""
    if not code:
        return ""
    if code in ("CNY", "RMB"):
        return "¥"
    if code == "USD":
        return "$"
    return code + " "


def _decimal_raw(value: Any) -> str | None:
    """把余额数值转成十进制文本；非数字返回 None，不伪造 0。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if abs(value) >= 1e21 or (value != 0 and abs(value) < 1e-6):
            text = ("%.12f" % value).rstrip("0").rstrip(".")
            return text or "0"
        return repr(value)
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def format_amount(value: Any, currency: Any = None) -> str:
    """金额文本：带币种前缀、千分位与两位小数；空或非数字显示「—」，不伪造 0。"""
    raw = _decimal_raw(value)
    if raw is None or not _DECIMAL_RE.fullmatch(raw):
        return "—"
    negative = raw.startswith("-")
    unsigned = raw[1:] if raw[:1] in "+-" else raw
    if "." in unsigned:
        int_raw, frac_raw = unsigned.split(".", 1)
    else:
        int_raw, frac_raw = unsigned, ""
    int_text = int_raw.lstrip("0") or "0"
    frac_digits = (frac_raw + "0" * 7)[:7]
    numerator = int(int_text) * 10 ** 7 + int(frac_digits)
    rounded = (numerator + 5) // 10
    scale = 10 ** 6
    int_part = str(rounded // scale)
    frac_part = str(rounded % scale).rjust(6, "0")
    while len(frac_part) > 2 and frac_part.endswith("0"):
        frac_part = frac_part[:-1]
    grouped = re.sub(r"(?<=\d)(?=(\d{3})+$)", ",", int_part)
    body = grouped + ("." + frac_part if frac_part else "")
    sign = "-" if negative and body != "0.00" else ""
    return sign + _currency_prefix(currency) + body


def format_timestamp(value: Any) -> str:
    """本地时间文本（与页面 formatTimestamp 同口径）；空显示「—」，不可解析原样返回。"""
    if not isinstance(value, str) or not value.strip():
        return "—"
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _currency_rank(currency: Any) -> int:
    code = currency.strip().upper() if isinstance(currency, str) else ""
    if code in ("CNY", "RMB"):
        return 0
    if not code:
        return 2
    return 1


def sort_balance_items(items: Any) -> list[dict[str, Any]]:
    """多币种稳定排序：CNY 在前，其余按币种字母序，无币种垫底，同币种内按类型与原顺序。"""
    indexed = [
        (index, item)
        for index, item in enumerate(items if isinstance(items, list) else [])
        if isinstance(item, dict)
    ]

    def key(pair: tuple[int, dict[str, Any]]) -> tuple[int, str, str, int]:
        index, item = pair
        currency = item.get("currency")
        code = currency.strip().upper() if isinstance(currency, str) else ""
        item_type = item.get("type")
        type_text = item_type.strip() if isinstance(item_type, str) else ""
        return (_currency_rank(currency), code, type_text, index)

    indexed.sort(key=key)
    return [item for _, item in indexed]


def _window_rank(window: Any) -> int:
    key = window.strip().lower() if isinstance(window, str) else ""
    if key in ("5h", "5_hour", "5_hours", "hourly", "1h"):
        return 0
    if key in ("daily", "day", "24h"):
        return 1
    if key in ("weekly", "week", "7d"):
        return 2
    if key in ("monthly", "month", "month_total", "monthly_total"):
        return 3
    if key in ("month_code", "monthly_code"):
        return 4
    if not key:
        return 5
    return 4


def sort_quota_pools(pools: Any) -> list[dict[str, Any]]:
    """额度池稳定排序：窗口先后、池编号、原顺序（与页面 sortQuotaPools 同口径）。"""
    indexed = [
        (index, pool)
        for index, pool in enumerate(pools if isinstance(pools, list) else [])
        if isinstance(pool, dict)
    ]

    def key(pair: tuple[int, dict[str, Any]]) -> tuple[int, str, int]:
        index, pool = pair
        pool_id = pool.get("id")
        return (_window_rank(pool.get("window")), pool_id if isinstance(pool_id, str) else "", index)

    indexed.sort(key=key)
    return [pool for _, pool in indexed]


def pool_usage_text(pool: Any) -> str:
    if not isinstance(pool, dict):
        return "额度使用率 —"
    label = pool_window_label(pool.get("window"))
    if pool.get("unlimited") is True:
        return label + " 无限"
    used = pool_used_percent(pool)
    if used is not None:
        return label + " 已用 " + format_percent(used)
    remaining = pool_remaining_percent(pool)
    if remaining is not None:
        return label + " 剩余 " + format_percent(remaining)
    return label + " 使用率 —"


def highest_used_pool(pools: Any) -> dict[str, Any] | None:
    """已用百分比最高的额度池；并列按窗口顺序，无法算百分比时退回无限 / 首个池。"""
    ordered = sort_quota_pools(pools)
    if not ordered:
        return None
    with_usage = [
        (used, index, pool)
        for index, pool in enumerate(ordered)
        for used in [pool_used_percent(pool)]
        if used is not None
    ]
    if with_usage:
        with_usage.sort(key=lambda item: (-item[0], item[1]))
        used, _, top = with_usage[0]
        return {"pool": top, "usedPercent": used, "text": pool_usage_text(top)}
    for pool in ordered:
        if pool.get("unlimited") is True:
            return {
                "pool": pool,
                "usedPercent": None,
                "text": pool_window_label(pool.get("window")) + " 无限",
            }
    return {"pool": ordered[0], "usedPercent": None, "text": pool_usage_text(ordered[0])}


def _balance_item_primary_text(item: dict[str, Any]) -> str:
    if item.get("unlimited") is True:
        return "无限"
    if item.get("available") is False:
        return "不可用"
    remaining = _finite_number(item.get("remaining"))
    if remaining is not None:
        return format_amount(remaining, item.get("currency"))
    return "—"


def _pick_primary_item(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        return None
    for item in items:
        if (
            item.get("unlimited") is True
            or item.get("available") is False
            or _finite_number(item.get("remaining")) is not None
        ):
            return item
    return items[0]


def _attention(
    provider_id: str,
    provider_name: str,
    reason: str,
    text: str,
    detail: str | None,
    fetched_at: str | None,
) -> dict[str, Any]:
    return {
        "provider_id": provider_id,
        "provider_name": provider_name,
        "reason": reason,
        "severity": ATTENTION_SEVERITY[reason],
        "text": text,
        "detail": detail,
        "fetched_at": fetched_at,
    }


def _zero_balance_attention(
    provider_id: str,
    provider_name: str,
    items: list[dict[str, Any]],
    fetched_at: str | None,
) -> dict[str, Any] | None:
    for item in items:
        if item.get("unlimited") is True:
            continue
        remaining = _finite_number(item.get("remaining"))
        if remaining is None or remaining > 0:
            continue
        text = "余额不足：" + format_amount(remaining, item.get("currency"))
        return _attention(provider_id, provider_name, "zero_balance", text, None, fetched_at)
    return None


def _quota_high_attention(
    provider_id: str,
    provider_name: str,
    pools: list[dict[str, Any]],
    fetched_at: str | None,
) -> dict[str, Any] | None:
    highest = highest_used_pool(pools)
    if not highest or highest["usedPercent"] is None or highest["usedPercent"] < 80:
        return None
    return _attention(provider_id, provider_name, "quota_high", highest["text"], None, fetched_at)


def sort_attentions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """关注项排序：严重度（失败 0 < 余额不足 1 < 额度偏高 2）、接入方编号、原因。"""
    return sorted(
        items,
        key=lambda item: (
            item.get("severity", 99),
            str(item.get("provider_id") or ""),
            ATTENTION_SEVERITY.get(item.get("reason"), 99),
        ),
    )


def provider_balance_summary(entry: Any) -> dict[str, Any]:
    """与页面 providerBalanceSummary 同口径的单接入方摘要与关注项。"""
    data = entry if isinstance(entry, dict) else {}
    provider_id = data.get("provider_id") if isinstance(data.get("provider_id"), str) else ""
    raw_name = data.get("provider_name")
    provider_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else provider_id
    raw_support = data.get("support")
    support = raw_support if isinstance(raw_support, str) and raw_support else "unknown"
    latest = data.get("latest") if isinstance(data.get("latest"), dict) else None
    raw_last_success = data.get("last_success_at")
    last_success_at = raw_last_success if isinstance(raw_last_success, str) and raw_last_success else None
    fetched_at: str | None = None
    if latest is not None:
        raw_fetched = latest.get("fetched_at")
        fetched_at = raw_fetched if isinstance(raw_fetched, str) and raw_fetched else None
    raw_balance = latest.get("balance") if latest is not None else None
    raw_quota = latest.get("quota") if latest is not None else None
    balance_items = sort_balance_items(raw_balance.get("items") if isinstance(raw_balance, dict) else [])
    quota_pools = sort_quota_pools(raw_quota.get("pools") if isinstance(raw_quota, dict) else [])
    highest_pool = highest_used_pool(quota_pools)

    def result(
        kind: str,
        value_text: str,
        summary_text: str,
        attentions: list[dict[str, Any]],
        detail: str | None = None,
    ) -> dict[str, Any]:
        return {
            "provider_id": provider_id,
            "provider_name": provider_name,
            "support": support,
            "summary_kind": kind,
            "status_text": SUMMARY_STATUS_TEXT[kind],
            "summary_value_text": value_text,
            "summary_text": summary_text,
            "detail": detail,
            "attentions": attentions,
            "fetched_at": fetched_at,
            "last_success_at": last_success_at,
        }

    if support == "unsupported":
        value_text = unsupported_reason_text(data.get("unsupported_reason"))
        return result("unsupported", value_text, "不支持余额查询：" + value_text, [])

    if latest is None:
        return result("never", "未查询", "上游余额：未查询", [])

    raw_status = latest.get("status") if isinstance(latest.get("status"), str) else ""
    if raw_status == "error":
        kind = "error"
    elif raw_status == "ok":
        kind = "ok"
    elif balance_items or quota_pools:
        kind = "ok"
    else:
        kind = "error"

    if kind == "error":
        raw_code = latest.get("error_code")
        code = raw_code if isinstance(raw_code, str) and raw_code else None
        reason_text = error_text(code or "balance_error")
        detail = "上次成功 " + format_timestamp(last_success_at) if last_success_at else None
        text = "最近查询失败：" + reason_text
        attention = _attention(provider_id, provider_name, "error", text, detail, fetched_at)
        return result("error", reason_text, text, [attention], detail)

    attentions: list[dict[str, Any]] = []
    zero = _zero_balance_attention(provider_id, provider_name, balance_items, fetched_at)
    if zero is not None:
        attentions.append(zero)
    quota = _quota_high_attention(provider_id, provider_name, quota_pools, fetched_at)
    if quota is not None:
        attentions.append(quota)

    if balance_items:
        primary = _pick_primary_item(balance_items)
        base_value = _balance_item_primary_text(primary) if primary is not None else "—"
        currencies = {
            item["currency"].strip().upper()
            for item in balance_items
            if isinstance(item.get("currency"), str) and item["currency"].strip()
        }
        value_text = (
            base_value + " 等 " + str(len(currencies)) + " 种"
            if base_value != "—" and len(currencies) > 1
            else base_value
        )
        return result("ok", value_text, "上游余额：" + value_text, attentions)

    if highest_pool is not None:
        value_text = " · ".join(pool_usage_text(pool) for pool in quota_pools)
        return result("ok", value_text, "套餐额度：" + value_text, attentions)

    return result("ok", "没有余额数据", "上游余额：没有余额数据", [])


def overview_balance_summary(entries: Any) -> dict[str, Any]:
    """与页面 overviewBalanceSummary 同口径的概览计数、关注项与空态标记。"""
    items = entries if isinstance(entries, list) else []
    counts = {
        "total": len(items),
        "queried": 0,
        "zero_balance": 0,
        "quota_high": 0,
        "failed": 0,
        "unsupported": 0,
        "never": 0,
    }
    collected: list[dict[str, Any]] = []
    for entry in items:
        summary = provider_balance_summary(entry)
        collected.extend(summary["attentions"])
        kind = summary["summary_kind"]
        if kind == "error":
            counts["queried"] += 1
            counts["failed"] += 1
            continue
        if kind == "unsupported":
            counts["unsupported"] += 1
            continue
        if kind == "never":
            counts["never"] += 1
            continue
        counts["queried"] += 1
        reasons = {attention.get("reason") for attention in summary["attentions"]}
        if "zero_balance" in reasons:
            counts["zero_balance"] += 1
        if "quota_high" in reasons:
            counts["quota_high"] += 1
    attention = sort_attentions(collected)
    counts_text = "已查询 %d · 余额不足 %d · 额度 ≥80%% %d · 失败 %d" % (
        counts["queried"],
        counts["zero_balance"],
        counts["quota_high"],
        counts["failed"],
    )
    return {
        "counts": counts,
        "attention": attention,
        "attention_total": len(attention),
        "no_queries": counts["queried"] == 0,
        "no_attention": len(attention) == 0,
        "empty": len(items) == 0,
        "counts_text": counts_text,
    }


def _log_warning(event: str, exc: BaseException | None = None) -> None:
    if exc is None:
        _LOGGER.warning("provider_balance_%s", event)
    else:
        _LOGGER.warning("provider_balance_%s error=%s", event, type(exc).__name__)


def load_gateway_presets(**kwargs: Any) -> list[dict[str, Any]]:
    """包一层便于测试替换；实际读取走 `gateway_presets.load_gateway_presets`。"""
    return gateway_presets.load_gateway_presets(**kwargs)


def _load_presets(base_url: str | None, token: str | None) -> list[dict[str, Any]] | None:
    try:
        presets = load_gateway_presets(base_url=base_url, token=token)
    except Exception as exc:  # 模板目录失败按能力未知降级，不把 502 抛给前端
        _log_warning("presets_unavailable", exc)
        return None
    if not isinstance(presets, list):
        return None
    return [item for item in presets if isinstance(item, dict)]


def _preset_map(presets: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    if not presets:
        return {}
    return {
        item["preset_id"]: item
        for item in presets
        if isinstance(item.get("preset_id"), str) and item["preset_id"]
    }


def _capability(
    preset_id: str | None,
    presets_map: dict[str, dict[str, Any]],
    presets_available: bool,
) -> dict[str, Any]:
    """按模板声明判定余额能力；不支持的模板不调用网关。"""
    if not presets_available:
        return {"supported": False, "reason": "presets_unavailable", "balance": None, "experimental": False, "adapter": None}
    if not preset_id or preset_id not in presets_map:
        return {"supported": False, "reason": "unknown_preset", "balance": None, "experimental": False, "adapter": None}
    balance = presets_map[preset_id].get("balance")
    if not isinstance(balance, dict) or not balance:
        return {"supported": False, "reason": "no_adapter", "balance": None, "experimental": False, "adapter": None}
    status = balance.get("status")
    if status == "unsupported":
        reason = balance.get("reason")
        if not isinstance(reason, str) or not reason:
            reason = "no_adapter"
        return {"supported": False, "reason": reason, "balance": balance, "experimental": False, "adapter": None}
    if status != "supported":
        return {"supported": False, "reason": "no_adapter", "balance": None, "experimental": False, "adapter": None}
    adapter = balance.get("adapter")
    return {
        "supported": True,
        "reason": None,
        "balance": balance,
        "experimental": bool(balance.get("experimental")),
        "adapter": adapter if isinstance(adapter, str) and adapter else None,
    }


def _support_info(
    preset_id: str | None,
    presets_map: dict[str, dict[str, Any]],
    presets_available: bool,
) -> tuple[str, str | None]:
    if not presets_available:
        return "unknown", None
    cap = _capability(preset_id, presets_map, True)
    if not cap["supported"]:
        return "unsupported", cap["reason"]
    return ("experimental" if cap["experimental"] else "supported"), None


def _open_registry(registry_db: Any) -> tuple[sqlite3.Connection | None, bool, tuple[int, str] | None]:
    if isinstance(registry_db, sqlite3.Connection):
        return registry_db, False, None
    if not registry_db:
        return None, False, (503, "registry_not_configured")
    path = Path(registry_db)
    if not path.exists():
        return None, False, (503, "registry_not_configured")
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None, False, (503, "registry_unreadable")
    return conn, True, None


def _provider_select(conn: sqlite3.Connection) -> str:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(providers)").fetchall()}
    name = "name" if "name" in columns else "NULL"
    enabled = "enabled" if "enabled" in columns else "1"
    ptype = '"type"' if "type" in columns else "NULL"
    return f"SELECT id, {name} AS name, {enabled} AS enabled, {ptype} AS type FROM providers"


def _row_to_provider(row: Any) -> dict[str, Any]:
    name = row["name"]
    ptype = row["type"]
    return {
        "id": row["id"],
        "name": name if isinstance(name, str) else "",
        "enabled": bool(row["enabled"]),
        "type": ptype if isinstance(ptype, str) and ptype else None,
    }


def _load_provider(registry_db: Any, provider_id: str) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
    conn, owned, error = _open_registry(registry_db)
    if error is not None:
        return None, error
    assert conn is not None
    try:
        select = _provider_select(conn)
        row = conn.execute(select + " WHERE id = ?", (provider_id,)).fetchone()
    except sqlite3.Error:
        return None, (503, "registry_unreadable")
    finally:
        if owned:
            conn.close()
    if row is None:
        return None, (404, "provider_not_found")
    provider = _row_to_provider(row)
    if not isinstance(provider["id"], str) or not provider["id"]:
        return None, (404, "provider_not_found")
    return provider, None


def _load_providers(registry_db: Any) -> tuple[list[dict[str, Any]] | None, tuple[int, str] | None]:
    conn, owned, error = _open_registry(registry_db)
    if error is not None:
        return None, error
    assert conn is not None
    try:
        select = _provider_select(conn)
        rows = conn.execute(select + " ORDER BY id").fetchall()
    except sqlite3.Error:
        return None, (503, "registry_unreadable")
    finally:
        if owned:
            conn.close()
    providers: list[dict[str, Any]] = []
    for row in rows:
        provider = _row_to_provider(row)
        if isinstance(provider["id"], str) and provider["id"]:
            providers.append(provider)
    providers.sort(key=lambda item: item["id"])
    return providers, None


def _open_admin_read(admin_db: Any) -> tuple[sqlite3.Connection | None, bool]:
    if isinstance(admin_db, sqlite3.Connection):
        return admin_db, False
    if not admin_db:
        return None, False
    path = Path(admin_db)
    if not path.exists():
        return None, False
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        return None, False
    return conn, True


def _safe_code(value: Any) -> str | None:
    if isinstance(value, str) and _ERROR_CODE_RE.fullmatch(value):
        return value
    return None


def _safe_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _project_balance(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"items": []}
    items_raw = raw.get("items")
    items: list[dict[str, Any]] = []
    for item in items_raw if isinstance(items_raw, list) else []:
        if not isinstance(item, dict):
            continue
        cleaned = {
            field: item[field]
            for field in balance_history.BALANCE_ITEM_FIELDS
            if field in item
        }
        if "components" in cleaned:
            components_raw = cleaned["components"]
            if isinstance(components_raw, list):
                cleaned["components"] = [
                    {key: comp[key] for key in ("name", "amount") if key in comp}
                    for comp in components_raw
                    if isinstance(comp, dict)
                ]
            else:
                cleaned.pop("components", None)
        items.append(cleaned)
    return {"items": items}


def _project_quota(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"pools": []}
    pools_raw = raw.get("pools")
    pools: list[dict[str, Any]] = []
    for pool in pools_raw if isinstance(pools_raw, list) else []:
        if not isinstance(pool, dict):
            continue
        pools.append({
            field: pool[field]
            for field in balance_history.QUOTA_POOL_FIELDS
            if field in pool
        })
    return {"pools": pools}


def _unsupported_envelope(
    provider_id: str,
    preset_id: str | None,
    reason: str,
    *,
    experimental: bool = False,
) -> dict[str, Any]:
    return {
        "provider_id": provider_id,
        "preset_id": preset_id,
        "ok": True,
        "status": "unsupported",
        "adapter": None,
        "parser_version": None,
        "experimental": bool(experimental),
        "fetched_at": None,
        "cached": False,
        "balance": {"items": []},
        "quota": {"pools": []},
        "reason": reason,
        "error": None,
        "upstream_status": None,
    }


def _sanitize_envelope(
    body: dict[str, Any],
    provider_id: str,
    preset_id: str | None,
) -> dict[str, Any]:
    """把网关信封裁剪为白名单字段，丢弃任何额外字段（上游地址、密钥、原始正文）。"""
    status = body.get("status")
    ok_value = body.get("ok")
    if not isinstance(ok_value, bool):
        ok_value = status in ("ok", "unsupported")
    parser_version = _safe_int(body.get("parser_version"))
    return {
        "provider_id": body.get("provider_id") if isinstance(body.get("provider_id"), str) else provider_id,
        "preset_id": body.get("preset_id") if "preset_id" in body else preset_id,
        "ok": ok_value,
        "status": status,
        "adapter": body.get("adapter") if isinstance(body.get("adapter"), str) else None,
        "parser_version": parser_version,
        "experimental": bool(body.get("experimental", False)),
        "fetched_at": body.get("fetched_at") if isinstance(body.get("fetched_at"), str) else None,
        "cached": bool(body.get("cached", False)),
        "balance": _project_balance(body.get("balance")),
        "quota": _project_quota(body.get("quota")),
        "reason": _safe_code(body.get("reason")),
        "error": _safe_code(body.get("error")),
        "upstream_status": _safe_int(body.get("upstream_status")),
    }


def _gateway_call(
    provider_id: str,
    *,
    gateway_base_url: str,
    admin_token: str,
    refresh: bool = False,
    timeout: float | None = None,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any], int | None]:
    """调用网关余额接口；返回 (响应体, None) 或 (错误体, HTTP 状态码)。"""
    if not admin_token:
        return {"error": "admin_token_not_configured"}, 503
    effective_timeout = GATEWAY_TIMEOUT if timeout is None else timeout
    base = (gateway_base_url or "").rstrip("/")
    host = (urlparse(base).hostname or "").lower()
    trust_env = not (host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"))
    owned = client is None
    http = client or httpx.Client(timeout=effective_timeout, trust_env=trust_env)
    headers = {
        "Authorization": "Bearer " + admin_token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    try:
        response = http.post(
            base + "/admin/providers/" + provider_id + "/balance",
            headers=headers,
            content=json.dumps({"refresh": bool(refresh)}).encode("utf-8"),
        )
    except httpx.HTTPError as exc:
        _log_warning("gateway_unreachable", exc)
        return {"error": "gateway_unreachable"}, 502
    finally:
        if owned:
            http.close()
    if response.status_code == 401:
        # 网关鉴权失败属于管理面配置问题，不能把 401 透传给浏览器触发登出
        return {"error": "gateway_auth_failed"}, 503
    if response.status_code == 404:
        # 旧网关可能根本没有余额路由（404 空体或纯文本），统一交给调用方降级为 unsupported
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        body_404 = parsed if isinstance(parsed, dict) else {}
        result: dict[str, Any] = {"error": _safe_code(body_404.get("error")) or "gateway_endpoint_missing"}
        upstream = _safe_int(body_404.get("status"))
        if upstream is not None:
            result["status"] = upstream
        return result, 404
    try:
        body = response.json()
    except ValueError:
        return {"error": "gateway_invalid_json", "status": response.status_code}, 502
    if not isinstance(body, dict):
        return {"error": "gateway_invalid_json", "status": response.status_code}, 502
    if response.status_code >= 400:
        error = body.get("error")
        safe_error = _safe_code(error)
        result: dict[str, Any] = {"error": safe_error or "gateway_http_error"}
        upstream = _safe_int(body.get("status"))
        if upstream is not None:
            result["status"] = upstream
        elif safe_error is None:
            result["gateway_status"] = response.status_code
        return result, response.status_code
    return body, None


def _record(
    admin_db: Any,
    provider_id: str,
    preset_id: str | None,
    adapter: str | None,
    response: dict[str, Any],
) -> bool:
    try:
        return bool(balance_history.record_snapshot(admin_db, provider_id, preset_id, adapter, response))
    except Exception as exc:  # 单条写失败不影响本次查询响应
        _log_warning("snapshot_write_failed", exc)
        return False


def _error_snapshot(error_code: str, fetched_at: str | None = None) -> dict[str, Any]:
    return {
        "status": "error",
        "error": error_code,
        "fetched_at": fetched_at or _now_iso(),
        "cached": False,
    }


def _error_code_from_envelope(body: dict[str, Any]) -> str:
    for key in ("error", "error_code", "reason"):
        value = _safe_code(body.get(key))
        if value:
            return value
    return "balance_error"


def _run_query(
    provider: dict[str, Any],
    capability: dict[str, Any],
    *,
    refresh: bool,
    admin_db: Any,
    gateway_base_url: str,
    admin_token: str,
    timeout: float | None,
    client: httpx.Client | None,
) -> tuple[int, dict[str, Any]]:
    provider_id = provider["id"]
    preset_id = provider["type"]
    base_fields = {"provider_name": provider["name"], "enabled": provider["enabled"]}

    if not capability["supported"]:
        envelope = _unsupported_envelope(provider_id, preset_id, capability["reason"])
        envelope.update(base_fields)
        envelope["history_recorded"] = False
        return 200, envelope

    if not admin_token:
        payload = {"ok": False, "provider_id": provider_id, **base_fields, "error": "admin_token_not_configured"}
        payload["history_recorded"] = False
        return 503, payload

    adapter = capability.get("adapter")
    body, gateway_status = _gateway_call(
        provider_id,
        gateway_base_url=gateway_base_url,
        admin_token=admin_token,
        refresh=refresh,
        timeout=timeout,
        client=client,
    )

    if gateway_status == 404 and _safe_code(body.get("error")) in (None, "gateway_endpoint_missing"):
        envelope = _unsupported_envelope(
            provider_id,
            preset_id,
            "gateway_endpoint_missing",
            experimental=bool(capability.get("experimental")),
        )
        envelope.update(base_fields)
        envelope["history_recorded"] = False
        return 200, envelope

    if gateway_status is not None:
        error_code = _safe_code(body.get("error")) or "gateway_http_error"
        recorded = False
        if error_code not in NON_RECORDABLE_ERRORS:
            recorded = _record(admin_db, provider_id, preset_id, adapter, _error_snapshot(error_code))
        payload: dict[str, Any] = {
            "ok": False,
            "provider_id": provider_id,
            **base_fields,
            "error": error_code,
        }
        upstream = _safe_int(body.get("status"))
        if upstream is not None:
            payload["status"] = upstream
        gateway_extra = _safe_int(body.get("gateway_status"))
        if gateway_extra is not None:
            payload["gateway_status"] = gateway_extra
        payload["history_recorded"] = recorded
        return gateway_status, payload

    status = body.get("status")
    if status == "unsupported":
        envelope = _sanitize_envelope(body, provider_id, preset_id)
        envelope.update(base_fields)
        envelope["history_recorded"] = False
        return 200, envelope

    if status == "error":
        error_code = _error_code_from_envelope(body)
        fetched_at = body.get("fetched_at") if isinstance(body.get("fetched_at"), str) else None
        recorded = _record(
            admin_db, provider_id, preset_id, body.get("adapter") or adapter,
            _error_snapshot(error_code, fetched_at),
        )
        payload = {
            "ok": False,
            "provider_id": provider_id,
            **base_fields,
            "error": error_code,
            "history_recorded": recorded,
        }
        upstream = _safe_int(body.get("upstream_status"))
        if upstream is not None:
            payload["status"] = upstream
        return 502, payload

    if status != "ok":
        payload = {
            "ok": False,
            "provider_id": provider_id,
            **base_fields,
            "error": "gateway_invalid_json",
            "history_recorded": False,
        }
        return 502, payload

    envelope = _sanitize_envelope(body, provider_id, preset_id)
    recorded = _record(
        admin_db, provider_id, preset_id, envelope.get("adapter") or adapter, body
    )
    envelope.update(base_fields)
    envelope["history_recorded"] = recorded
    return 200, envelope


def query_provider_balance(
    provider_id: str,
    *,
    refresh: bool = False,
    registry_db: Any = None,
    admin_db: Any = None,
    gateway_base_url: str = "",
    admin_token: str = "",
    timeout: float | None = None,
    client: httpx.Client | None = None,
) -> tuple[int, dict[str, Any]]:
    """单接入方余额 / 额度查询；返回 (HTTP 状态码, 响应体)。"""
    if not isinstance(provider_id, str) or not PROVIDER_ID_RE.fullmatch(provider_id):
        return 422, {"ok": False, "error": "invalid_provider_id"}
    provider, error = _load_provider(registry_db, provider_id)
    if error is not None:
        return error[0], {"ok": False, "error": error[1]}
    assert provider is not None
    if not admin_token:
        return 503, {
            "ok": False,
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "enabled": provider["enabled"],
            "error": "admin_token_not_configured",
            "history_recorded": False,
        }
    presets = _load_presets(gateway_base_url, admin_token)
    capability = _capability(provider["type"], _preset_map(presets), presets is not None)
    return _run_query(
        provider,
        capability,
        refresh=bool(refresh),
        admin_db=admin_db,
        gateway_base_url=gateway_base_url,
        admin_token=admin_token,
        timeout=timeout,
        client=client,
    )


def _validate_batch_ids(provider_ids: Any) -> list[str] | None:
    if provider_ids is None:
        return None
    if not isinstance(provider_ids, list) or not provider_ids:
        raise ValueError("invalid_provider_ids")
    if len(provider_ids) > BATCH_MAX_ITEMS:
        raise ValueError("invalid_provider_ids")
    seen: set[str] = set()
    ordered: list[str] = []
    for item in provider_ids:
        if not isinstance(item, str) or not PROVIDER_ID_RE.fullmatch(item):
            raise ValueError("invalid_provider_ids")
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _to_batch_item(provider: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    status = payload.get("status")
    if status in ("ok", "unsupported"):
        item = dict(payload)
        item.setdefault("provider_id", provider["id"])
        item["provider_name"] = provider["name"]
        item["enabled"] = provider["enabled"]
        return item
    item = {
        "provider_id": provider["id"],
        "provider_name": provider["name"],
        "enabled": provider["enabled"],
        "ok": False,
        "status": "error",
        "error": _safe_code(payload.get("error")) or "gateway_http_error",
    }
    upstream = _safe_int(payload.get("status"))
    if upstream is not None:
        item["upstream_status"] = upstream
    gateway_extra = _safe_int(payload.get("gateway_status"))
    if gateway_extra is not None:
        item["gateway_status"] = gateway_extra
    item["history_recorded"] = bool(payload.get("history_recorded", False))
    return item


def _batch_worker(
    provider: dict[str, Any],
    capability: dict[str, Any],
    *,
    refresh: bool,
    admin_db: Any,
    gateway_base_url: str,
    admin_token: str,
    timeout: float | None,
    client: httpx.Client | None,
) -> tuple[int, dict[str, Any]]:
    return _run_query(
        provider,
        capability,
        refresh=refresh,
        admin_db=admin_db,
        gateway_base_url=gateway_base_url,
        admin_token=admin_token,
        timeout=timeout,
        client=client,
    )


def query_balances(
    provider_ids: Any = None,
    refresh: bool = False,
    *,
    registry_db: Any = None,
    admin_db: Any = None,
    gateway_base_url: str = "",
    admin_token: str = "",
    timeout: float | None = None,
    client: httpx.Client | None = None,
) -> tuple[int, dict[str, Any]]:
    """批量查询余额；不支持的接入方直接生成项，支持的最多 4 个并发调用网关。"""
    try:
        selected = _validate_batch_ids(provider_ids)
    except ValueError:
        return 422, {"ok": False, "error": "invalid_provider_ids"}

    if not admin_token:
        return 503, {"ok": False, "error": "admin_token_not_configured"}

    providers, error = _load_providers(registry_db)
    if error is not None:
        return error[0], {"ok": False, "error": error[1]}
    assert providers is not None
    if selected is None and len(providers) > BATCH_MAX_ITEMS:
        return 422, {"ok": False, "error": "invalid_provider_ids"}
    by_id = {provider["id"]: provider for provider in providers}
    ordered_ids = selected if selected is not None else sorted(by_id)

    presets = _load_presets(gateway_base_url, admin_token)
    presets_map = _preset_map(presets)
    presets_available = presets is not None
    results: list[dict[str, Any] | None] = [None] * len(ordered_ids)
    work: list[tuple[int, dict[str, Any], dict[str, Any]]] = []

    for index, provider_id in enumerate(ordered_ids):
        provider = by_id.get(provider_id)
        if provider is None:
            results[index] = {
                "provider_id": provider_id,
                "ok": False,
                "status": "error",
                "error": "provider_not_found",
            }
            continue
        capability = _capability(provider["type"], presets_map, presets_available)
        if not capability["supported"]:
            envelope = _unsupported_envelope(provider_id, provider["type"], capability["reason"])
            envelope.update({"provider_name": provider["name"], "enabled": provider["enabled"]})
            envelope["history_recorded"] = False
            results[index] = envelope
            continue
        work.append((index, provider, capability))

    if work:
        item_timeout = BATCH_ITEM_TIMEOUT if timeout is None else timeout
        max_workers = max(1, min(BATCH_CONCURRENCY, len(work)))
        started_at: dict[int, float] = {}
        started_lock = threading.Lock()

        def run_item(index: int, provider: dict[str, Any], capability: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            with started_lock:
                started_at[index] = time.monotonic()
            return _batch_worker(
                provider,
                capability,
                refresh=bool(refresh),
                admin_db=admin_db,
                gateway_base_url=gateway_base_url,
                admin_token=admin_token,
                timeout=item_timeout,
                client=client,
            )

        def timeout_result(provider: dict[str, Any]) -> dict[str, Any]:
            return {
                "provider_id": provider["id"],
                "provider_name": provider["name"],
                "enabled": provider["enabled"],
                "ok": False,
                "status": "error",
                "error": "gateway_unreachable",
                "history_recorded": False,
            }

        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="provider-balance"
        )
        futures = {
            pool.submit(run_item, index, provider, capability): index
            for index, provider, capability in work
        }
        pending = set(futures)
        try:
            while pending:
                done, _ = concurrent.futures.wait(
                    pending, timeout=0.02, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in done:
                    pending.discard(future)
                    index = futures[future]
                    provider = by_id[ordered_ids[index]]
                    try:
                        _status, payload = future.result()
                        results[index] = _to_batch_item(provider, payload)
                    except Exception as exc:
                        _log_warning("batch_item_failed", exc)
                        results[index] = timeout_result(provider)
                if not pending:
                    break
                now = time.monotonic()
                for future in list(pending):
                    index = futures[future]
                    with started_lock:
                        started = started_at.get(index)
                    if started is not None and now - started >= item_timeout:
                        pending.discard(future)
                        provider = by_id[ordered_ids[index]]
                        _log_warning("batch_item_timeout")
                        results[index] = timeout_result(provider)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    final_results = [item if isinstance(item, dict) else {
        "provider_id": ordered_ids[index],
        "ok": False,
        "status": "error",
        "error": "gateway_unreachable",
    } for index, item in enumerate(results)]

    summary = {"total": len(final_results), "ok": 0, "unsupported": 0, "error": 0}
    for item in final_results:
        status = item.get("status")
        if status == "ok":
            summary["ok"] += 1
        elif status == "unsupported":
            summary["unsupported"] += 1
        else:
            summary["error"] += 1
    return 200, {
        "ok": True,
        "queried_at": _now_iso(),
        "summary": summary,
        "results": final_results,
    }


def history(
    provider_id: str,
    range: str | None = None,
    limit: int | None = None,
    *,
    range_key: str | None = None,
    registry_db: Any = None,
    admin_db: Any = None,
) -> tuple[int, dict[str, Any]]:
    """历史快照与趋势；参数非法 422，缺表 503，接入方不存在 404。"""
    if not isinstance(provider_id, str) or not PROVIDER_ID_RE.fullmatch(provider_id):
        return 422, {"ok": False, "error": "invalid_provider_id"}
    if range is None:
        range = range_key
    selected_range = balance_history.DEFAULT_RANGE if range is None else range
    if not isinstance(selected_range, str) or selected_range not in balance_history.RANGE_DAYS:
        return 422, {"ok": False, "error": "invalid_history_query"}
    selected_limit = balance_history.DEFAULT_LIMIT if limit is None else limit
    if (
        isinstance(selected_limit, bool)
        or not isinstance(selected_limit, int)
        or not (balance_history.MIN_LIMIT <= selected_limit <= balance_history.MAX_LIMIT)
    ):
        return 422, {"ok": False, "error": "invalid_history_query"}

    _provider, error = _load_provider(registry_db, provider_id)
    if error is not None:
        return error[0], {"ok": False, "error": error[1]}

    try:
        result = balance_history.query_history(admin_db, provider_id, selected_range, selected_limit)
    except balance_history.BalanceHistoryValidationError:
        return 422, {"ok": False, "error": "invalid_history_query"}
    except balance_history.BalanceHistoryNotReady:
        return 503, {"ok": False, "error": "balance_history_not_ready"}
    except sqlite3.Error:
        return 503, {"ok": False, "error": "balance_history_not_ready"}

    return 200, {
        "sampled_at": _now_iso(),
        "provider_id": provider_id,
        "range": selected_range,
        "from": result.get("from"),
        "to": result.get("to"),
        "retention": {
            "days": balance_history.RETENTION_DAYS,
            "max_per_provider": balance_history.MAX_PER_PROVIDER,
        },
        "snapshots": result.get("snapshots", []),
        "trend": result.get("trend", {"balance_series": [], "quota_series": []}),
        "truncated": bool(result.get("truncated", False)),
    }


def _parse_latest_ids(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        tokens = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        tokens = list(raw)
    else:
        raise ValueError("invalid_provider_ids")
    if not tokens or len(tokens) > BATCH_MAX_ITEMS:
        raise ValueError("invalid_provider_ids")
    seen: set[str] = set()
    ordered: list[str] = []
    for token in tokens:
        if not isinstance(token, str) or not PROVIDER_ID_RE.fullmatch(token):
            raise ValueError("invalid_provider_ids")
        if token not in seen:
            seen.add(token)
            ordered.append(token)
    return ordered


def _parse_payload_json(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _load_latest_snapshots(
    admin_db: Any,
    provider_ids: list[str],
) -> dict[str, tuple[dict[str, Any] | None, str | None]]:
    result: dict[str, tuple[dict[str, Any] | None, str | None]] = {
        provider_id: (None, None) for provider_id in provider_ids
    }
    if not provider_ids:
        return result
    conn, owned = _open_admin_read(admin_db)
    if conn is None:
        return result
    try:
        for provider_id in provider_ids:
            try:
                row = conn.execute(
                    "SELECT status, fetched_at, error_code, payload_json FROM provider_balance_snapshots"
                    " WHERE provider_id = ? ORDER BY fetched_at DESC, id DESC LIMIT 1",
                    (provider_id,),
                ).fetchone()
                if row is not None:
                    status = row[0]
                    fetched_at = row[1] if isinstance(row[1], str) else None
                    error_code = _safe_code(row[2])
                    payload_json = row[3]
                else:
                    status, fetched_at, error_code, payload_json = None, None, None, None
                success_row = conn.execute(
                    "SELECT MAX(fetched_at) FROM provider_balance_snapshots"
                    " WHERE provider_id = ? AND status = 'ok'",
                    (provider_id,),
                ).fetchone()
                last_success = success_row[0] if success_row and isinstance(success_row[0], str) else None
            except sqlite3.Error:
                # 旧管理库可能没有快照表：空摘要降级，不抛 500
                break
            latest: dict[str, Any] | None = None
            if row is not None and status in ("ok", "error") and fetched_at is not None:
                balance = {"items": []}
                quota = {"pools": []}
                if status == "ok":
                    payload = _parse_payload_json(payload_json)
                    if payload is not None:
                        balance = _project_balance(payload.get("balance"))
                        quota = _project_quota(payload.get("quota"))
                latest = {
                    "status": status,
                    "fetched_at": fetched_at,
                    "error_code": error_code,
                    "balance": balance,
                    "quota": quota,
                }
            result[provider_id] = (latest, last_success)
    finally:
        if owned:
            conn.close()
    return result


def latest_balances(
    provider_ids: Any = None,
    *,
    registry_db: Any = None,
    admin_db: Any = None,
    gateway_base_url: str = "",
    admin_token: str = "",
) -> tuple[int, dict[str, Any]]:
    """最新快照摘要：只读登记库、模板目录与管理库，不写快照、不查询上游。"""
    try:
        selected_ids = _parse_latest_ids(provider_ids)
    except ValueError:
        return 422, {"ok": False, "error": "invalid_provider_ids"}

    providers, error = _load_providers(registry_db)
    if error is not None:
        return error[0], {"ok": False, "error": error[1]}
    assert providers is not None
    if selected_ids is not None:
        by_id = {provider["id"]: provider for provider in providers}
        providers = [by_id[provider_id] for provider_id in selected_ids if provider_id in by_id]
    else:
        providers.sort(key=lambda item: item["id"])

    presets = _load_presets(gateway_base_url, admin_token)
    presets_map = _preset_map(presets)
    presets_available = presets is not None
    snapshots = _load_latest_snapshots(admin_db, [provider["id"] for provider in providers])

    rows: list[dict[str, Any]] = []
    for provider in providers:
        support, unsupported_reason = _support_info(
            provider["type"], presets_map, presets_available
        )
        latest, last_success_at = snapshots.get(provider["id"], (None, None))
        rows.append({
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "preset_id": provider["type"],
            "enabled": provider["enabled"],
            "support": support,
            "unsupported_reason": unsupported_reason,
            "latest": latest,
            "last_success_at": last_success_at,
        })
    return 200, {"sampled_at": _now_iso(), "providers": rows}


def is_balance_entry_stale(
    entry: Any,
    now_ms: int | None = None,
    stale_ms: int = AUTO_REFRESH_STALE_MS,
) -> bool:
    """与页面同口径：仅 supported / experimental；快照缺失、抓取时间缺失 / 不可解析或达到 5 分钟即过期。"""
    if not isinstance(entry, dict):
        return False
    if entry.get("support") not in AUTO_REFRESH_SUPPORT:
        return False
    latest = entry.get("latest")
    fetched_at = latest.get("fetched_at") if isinstance(latest, dict) else None
    if not isinstance(fetched_at, str) or not fetched_at.strip():
        return True
    try:
        parsed = datetime.fromisoformat(fetched_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
    return current_ms - int(parsed.timestamp() * 1000) >= stale_ms


def stale_provider_ids(
    entries: Any,
    *,
    now_ms: int | None = None,
    stale_ms: int = AUTO_REFRESH_STALE_MS,
) -> list[str]:
    """按最新摘要顺序列出缺失或过期的支持类接入方编号（去重保序，不按启停过滤）。"""
    if not isinstance(entries, list):
        return []
    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
    seen: set[str] = set()
    ids: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        provider_id = entry.get("provider_id")
        if not isinstance(provider_id, str) or not provider_id or provider_id in seen:
            continue
        if not is_balance_entry_stale(entry, current_ms, stale_ms):
            continue
        seen.add(provider_id)
        ids.append(provider_id)
    return ids


def _refresh_error_text(code: Any) -> str:
    if isinstance(code, str) and code:
        return ERROR_TEXT.get(code, code)
    return ERROR_TEXT["balance_error"]


def latest_balances_with_auto_refresh(
    provider_ids: Any = None,
    *,
    now_ms: int | None = None,
    stale_ms: int = AUTO_REFRESH_STALE_MS,
    registry_db: Any = None,
    admin_db: Any = None,
    gateway_base_url: str = "",
    admin_token: str = "",
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """先读最新快照；对缺失或过期的支持类接入方按 100 分块 refresh=False 刷新后重读。

    返回 (状态码, 最新摘要响应, refresh 摘要)。任一分块或重读失败时保留首读结果，
    refresh.ok=false 并给出失败原因，不重读、不覆盖。
    """
    query_kwargs = {
        "registry_db": registry_db,
        "admin_db": admin_db,
        "gateway_base_url": gateway_base_url,
        "admin_token": admin_token,
    }
    no_refresh = {"attempted": False, "stale_provider_ids": [], "ok": True, "error": None}
    status, payload = latest_balances(provider_ids, **query_kwargs)
    if status != 200:
        return status, payload, no_refresh
    entries = payload.get("providers") if isinstance(payload, dict) else None
    stale_ids = stale_provider_ids(entries, now_ms=now_ms, stale_ms=stale_ms)
    if not stale_ids:
        return status, payload, no_refresh

    refresh = {"attempted": True, "stale_provider_ids": stale_ids, "ok": False, "error": None}
    for start in range(0, len(stale_ids), AUTO_REFRESH_CHUNK_SIZE):
        chunk = stale_ids[start:start + AUTO_REFRESH_CHUNK_SIZE]
        try:
            chunk_status, chunk_payload = query_balances(chunk, refresh=False, **query_kwargs)
        except Exception as exc:  # noqa: BLE001
            _log_warning("auto_refresh_failed", exc)
            refresh["error"] = "自动刷新失败（%s）" % type(exc).__name__
            return status, payload, refresh
        if chunk_status != 200:
            code = chunk_payload.get("error") if isinstance(chunk_payload, dict) else None
            refresh["error"] = _refresh_error_text(code)
            return status, payload, refresh

    try:
        reread_status, reread_payload = latest_balances(provider_ids, **query_kwargs)
    except Exception as exc:  # noqa: BLE001
        _log_warning("auto_refresh_reread_failed", exc)
        refresh["error"] = "自动刷新失败（%s）" % type(exc).__name__
        return status, payload, refresh
    if reread_status != 200:
        code = reread_payload.get("error") if isinstance(reread_payload, dict) else None
        refresh["error"] = _refresh_error_text(code)
        return status, payload, refresh
    refresh["ok"] = True
    return reread_status, reread_payload, refresh
