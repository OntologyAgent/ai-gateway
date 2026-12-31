"""V1.2 告警与通知（M5.8 / M11.1–M11.7 / M14.21）。

- 规则：配额阈值、成本异常、上游故障、凭证到期、安全通知、入驻任务失败、上游跟踪失败；每类有默认配置。
- 通知渠道：webhook / 飞书 / 企业微信 / 邮件。凭据只走环境变量：渠道配置里保存的是变量名（*_ref），
  不是 URL 或口令本身；日志与响应都不出现值。
- 订阅与静默：规则的 channel_ids / recipients / subscriber_roles 控制谁能收到哪类；silences 在窗口内静默。
- 评估：按规则计算并落 alert_events（dedupe 去重）；发送失败重试并记 alert_deliveries，不回滚任何写入。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import smtplib
import sqlite3
import ssl
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.system import catalog_governance as catalog_governance
from server.system import write_confirm as confirm_layer

router = APIRouter()

RULE_KINDS = (
    "quota_threshold",
    "cost_anomaly",
    "upstream_failure",
    "credential_expiry",
    "security",
    "onboarding_failure",
    "tracking_failure",
)
CHANNEL_KINDS = ("webhook", "feishu", "wecom", "email")
ENV_REF_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
DEFAULT_CONFIGS: dict[str, dict[str, Any]] = {
    "quota_threshold": {"thresholds": [50, 80, 100]},
    "cost_anomaly": {
        "day_over_day_percent": 100,
        "key_spike_percent": 200,
        "price_change_percent": 50,
    },
    "upstream_failure": {
        "circuit_open": True,
        "consecutive_5xx": 5,
        "ttft_degradation_percent": 100,
    },
    "credential_expiry": {"key_expiry_days": 7, "upstream_rotation_days": 90},
    "security": {},
    "onboarding_failure": {"enabled": True, "thresholds": {"attempts": 1}},
    "tracking_failure": {
        "enabled": True,
        "consecutive_failures": 3,
        "parse_failures": 1,
        "analysis_unavailable": 3,
    },
}
DEFAULT_RULES = [
    ("quota-default", "quota_threshold", "配额阈值告警"),
    ("cost-default", "cost_anomaly", "成本异常告警"),
    ("upstream-default", "upstream_failure", "上游故障告警"),
    ("credential-default", "credential_expiry", "凭证到期提醒"),
    ("security-default", "security", "安全通知"),
    ("onboarding-default", "onboarding_failure", "入驻任务失败告警"),
    ("tracking-default", "tracking_failure", "上游跟踪失败告警"),
]


def _main():
    from server import main

    return main


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _admin_conn(admin_db: str, *, write: bool = False) -> sqlite3.Connection | None:
    if not admin_db or not Path(admin_db).exists():
        return None
    conn = sqlite3.connect(
        admin_db,
        timeout=5,
        isolation_level=None if write else "",
    )
    conn.row_factory = sqlite3.Row
    if write:
        conn.execute("PRAGMA busy_timeout=5000")
    else:
        conn.execute("PRAGMA query_only=ON")
    return conn


def _ro(path: str | None) -> sqlite3.Connection | None:
    if not path or not Path(path).exists():
        return None
    conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _json_col(raw: Any, default: Any) -> Any:
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw.strip() else default
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def _num_text(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        if float(value).is_integer():
            return str(int(value))
        return ("%g" % value)
    return str(value)


def rule_config_summary(kind: str, config: Any) -> str:
    """把各类告警规则配置转成可读的中文阈值/条件摘要；与页面、对话共用同一份文本。"""
    cfg = config if isinstance(config, dict) else {}
    kind = str(kind or "")
    if kind == "quota_threshold":
        thresholds = cfg.get("thresholds")
        if not isinstance(thresholds, list) or not thresholds:
            thresholds = DEFAULT_CONFIGS["quota_threshold"]["thresholds"]
        return "配额阈值：" + " / ".join(_num_text(item) + "%" for item in thresholds)
    if kind == "cost_anomaly":
        day = _num_text(cfg.get("day_over_day_percent", 100))
        spike = _num_text(cfg.get("key_spike_percent", 200))
        price = _num_text(cfg.get("price_change_percent", 50))
        return f"令牌日环比上升 {day}%；单密钥突增 {spike}%；单价变化 {price}%"
    if kind == "upstream_failure":
        circuit = "熔断器打开时告警" if cfg.get("circuit_open", True) else "熔断器打开不告警"
        consecutive = _num_text(cfg.get("consecutive_5xx", 5))
        ttft = _num_text(cfg.get("ttft_degradation_percent", 100))
        return f"{circuit}；连续 5xx 达 {consecutive} 次；首字节时间恶化 {ttft}%"
    if kind == "credential_expiry":
        key_days = _num_text(cfg.get("key_expiry_days", 7))
        rotation_days = _num_text(cfg.get("upstream_rotation_days", 90))
        return f"密钥到期前 {key_days} 天提醒；上游凭证 {rotation_days} 天未轮换提醒"
    if kind == "security":
        return "安全事件（改密、重置密码等）即时通知"
    if kind == "onboarding_failure":
        raw = cfg.get("thresholds", {"attempts": 1})
        if isinstance(raw, dict):
            thresholds = [_num_text(raw.get("attempts", 1))]
        elif isinstance(raw, list) and raw:
            thresholds = [_num_text(item) for item in raw]
        else:
            thresholds = ["1"]
        suffix = "" if cfg.get("enabled", True) else "（已停用）"
        return f"入驻任务失败达 {' / '.join(thresholds)} 次告警{suffix}"
    if kind == "tracking_failure":
        consecutive = _num_text(cfg.get("consecutive_failures", 3))
        parse = _num_text(cfg.get("parse_failures", 1))
        analysis = _num_text(cfg.get("analysis_unavailable", 3))
        suffix = "" if cfg.get("enabled", True) else "（已停用）"
        return f"跟踪连续失败 {consecutive} 次、解析失败 {parse} 次、分析不可用 {analysis} 次告警{suffix}"
    if not cfg:
        return "按默认配置"
    text = json.dumps(cfg, ensure_ascii=False, sort_keys=True)
    return "配置：" + (text if len(text) <= 120 else text[:119] + "…")


_DETAIL_DROP_KEYS = frozenset(
    {
        "request", "response", "request_body", "response_body", "body", "payload",
        "prompt", "messages", "content", "headers", "authorization", "cookie",
        "token", "password", "passwd", "secret", "api_key", "apikey",
        "credential", "credentials",
    }
)


def _redact_detail(detail: Any) -> Any:
    """事件详情脱敏：丢弃请求/响应正文与凭据字段，字符串递归脱敏并截断；数字与结构不动。"""
    if isinstance(detail, dict):
        cleaned: dict[str, Any] = {}
        for key, value in detail.items():
            name = str(key)
            lower = name.lower()
            if lower in _DETAIL_DROP_KEYS or lower.endswith("_body") or lower.endswith("_content"):
                continue
            cleaned[name] = _redact_detail(value)
        return cleaned
    if isinstance(detail, list):
        return [_redact_detail(item) for item in detail]
    if isinstance(detail, str):
        return _redact_text(detail)
    return detail


_EVENT_DETAIL_LABELS: dict[str, str] = {
    "scope_kind": "范围类型",
    "scope_id": "范围",
    "period": "周期",
    "threshold": "阈值",
    "used_percent": "已用",
    "percent": "比例",
    "provider": "上游",
    "provider_id": "接入方",
    "source_id": "来源",
    "count": "次数",
    "consecutive_failures": "连续失败",
    "parse_failures": "解析失败",
    "analysis_unavailable": "分析不可用",
    "recent_ms": "近期首字节",
    "baseline_ms": "基线首字节",
    "previous": "此前",
    "current": "当前",
    "error": "错误",
    "last_error": "最近错误",
    "job_id": "任务",
    "attempts": "尝试次数",
    "updated_at": "更新时间",
    "virtual_key_id": "密钥",
    "price_id": "价格",
    "model": "模型",
    "field": "字段",
    "version": "版本",
    "circuit_key": "熔断键",
    "opened_at": "打开时间",
    "credential": "凭证",
    "expires_at": "到期时间",
    "key_prefix": "密钥前缀",
    "reason": "原因",
    "rotation_days": "轮换周期",
    "run_id": "运行",
    "fallback_reason": "回退原因",
    "silenced": "已静默",
    "silence_reason": "静默理由",
}


def event_detail_summary(detail: Any) -> str:
    """把告警事件详情转成有界中文摘要；文本先脱敏，过长截断。"""
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            detail = {"text": detail}
    if not isinstance(detail, dict):
        detail = {}

    def val(key: str) -> str:
        value = detail.get(key)
        if value is None:
            return ""
        return _redact_text(value if not isinstance(value, (dict, list)) else json.dumps(value, ensure_ascii=False), 80)

    metric = str(detail.get("metric") or "")
    text = ""
    if metric == "quota_threshold":
        scope = val("scope_id") or val("scope_kind") or "未知范围"
        parts = [f"配额告警：{scope}"]
        used = detail.get("used_percent")
        percent = detail.get("percent")
        if used is not None:
            parts.append(f"已用 {_num_text(used)}%")
        elif percent is not None:
            parts.append(f"已达 {_num_text(percent)}%")
        if detail.get("threshold") is not None:
            parts.append(f"阈值 {_num_text(detail.get('threshold'))}%")
        text = "，".join(parts)
    elif metric == "consecutive_failures":
        target = "/".join(item for item in (val("provider_id") or val("provider"), val("source_id")) if item)
        count = detail.get("consecutive_failures")
        if count is None:
            count = detail.get("count")
        text = f"上游{f' {target}' if target else ''}连续失败 {_num_text(count if count is not None else 0)} 次"
        if detail.get("threshold") is not None:
            text += f"（阈值 {_num_text(detail.get('threshold'))}）"
        if val("error"):
            text += "；错误：" + val("error")
    elif metric == "parse_failure":
        target = "/".join(item for item in (val("provider_id"), val("source_id")) if item)
        text = f"上游跟踪{f' {target}' if target else ''}解析失败 {_num_text(detail.get('parse_failures', 0))} 次"
        if detail.get("threshold") is not None:
            text += f"（阈值 {_num_text(detail.get('threshold'))}）"
        if val("error"):
            text += "；错误：" + val("error")
    elif metric == "analysis_unavailable":
        target = "/".join(item for item in (val("provider_id"), val("source_id")) if item)
        text = f"上游跟踪{f' {target}' if target else ''}分析不可用 {_num_text(detail.get('analysis_unavailable', 0))} 次"
        if detail.get("threshold") is not None:
            text += f"（阈值 {_num_text(detail.get('threshold'))}）"
        if val("fallback_reason"):
            text += "；原因：" + val("fallback_reason")
    elif metric == "consecutive_5xx":
        provider = val("provider") or "未知上游"
        text = f"上游 {provider} 最近一小时连续 5xx {_num_text(detail.get('count', 0))} 次"
        if detail.get("threshold") is not None:
            text += f"（阈值 {_num_text(detail.get('threshold'))}）"
    elif metric == "ttft_degradation":
        provider = val("provider") or "未知上游"
        text = f"上游 {provider} 首字节时间恶化 {_num_text(detail.get('percent', 0))}%"
        if detail.get("recent_ms") is not None and detail.get("baseline_ms") is not None:
            text += f"（近期 {_num_text(detail.get('recent_ms'))} ms，基线 {_num_text(detail.get('baseline_ms'))} ms）"
    elif metric == "circuit_open":
        key = val("circuit_key") or "未知线路"
        text = f"熔断器打开：{key}"
        if detail.get("consecutive_failures") is not None:
            text += f"（连续失败 {_num_text(detail.get('consecutive_failures'))} 次）"
    elif metric == "tokens_day_over_day":
        text = f"令牌日环比上升 {_num_text(detail.get('percent', 0))}%（{_num_text(detail.get('previous', 0))} → {_num_text(detail.get('current', 0))}）"
    elif metric == "key_spike":
        text = f"密钥 {val('virtual_key_id') or '—'} 单日令牌突增 {_num_text(detail.get('percent', 0))}%（{_num_text(detail.get('previous', 0))} → {_num_text(detail.get('current', 0))}）"
    elif metric == "unit_price_change":
        text = (
            f"单价异常：{val('price_id') or '—'} 的 {val('field') or '—'} 变化 "
            f"{_num_text(detail.get('percent', 0))}%（{_num_text(detail.get('previous', 0))} → {_num_text(detail.get('current', 0))}）"
        )
    elif metric == "onboarding_job_failed":
        text = f"入驻任务 {val('job_id') or '—'} 失败 {_num_text(detail.get('attempts', 0))} 次"
        if detail.get("threshold") is not None:
            text += f"（阈值 {_num_text(detail.get('threshold'))}）"
        if val("last_error"):
            text += "；最近错误：" + val("last_error")
    else:
        parts: list[str] = []
        for key, value in detail.items():
            if key in ("recipients", "metric") or value is None or value == "":
                continue
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            if isinstance(value, str):
                value = _redact_text(value, 80)
            label = _EVENT_DETAIL_LABELS.get(key, key)
            parts.append(f"{label}：{value}")
        text = "详情：" + "；".join(parts) if parts else "无更多详情"
    return _redact_text(text, 240)


def _channel_public(row: sqlite3.Row, *, redact_headers: bool = True) -> dict[str, Any]:
    config = _json_col(row["config_json"], {})
    if redact_headers and isinstance(config, dict) and "headers" in config:
        config = dict(config)
        headers = config.get("headers")
        config["headers"] = sorted(str(name) for name in headers) if isinstance(headers, dict) else []
    return {
        "id": str(row["id"]),
        "kind": str(row["kind"]),
        "name": str(row["name"]),
        "config": config,
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _rule_public(row: sqlite3.Row) -> dict[str, Any]:
    kind = str(row["kind"])
    config = _json_col(row["config_json"], {})
    return {
        "id": str(row["id"]),
        "kind": kind,
        "name": str(row["name"]),
        "enabled": bool(row["enabled"]),
        "config": config,
        "config_summary": rule_config_summary(kind, config),
        "channel_ids": _json_col(row["channel_ids_json"], []),
        "recipients": _json_col(row["recipients_json"], []),
        "subscriber_roles": _json_col(row["subscriber_roles_json"], []),
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def _event_public(row: sqlite3.Row) -> dict[str, Any]:
    detail = _redact_detail(_json_col(row["detail_json"], {}))
    return {
        "id": int(row["id"]),
        "ts": row["ts"],
        "rule_id": row["rule_id"],
        "kind": row["kind"],
        "severity": row["severity"],
        "title": row["title"],
        "detail": detail,
        "detail_summary": event_detail_summary(detail),
        "dedupe_key": row["dedupe_key"],
        "status": row["status"],
        "acknowledged_by": row["acknowledged_by"],
        "acknowledged_at": row["acknowledged_at"],
    }


def validate_channel_payload(body: dict[str, Any]) -> str | None:
    cid = body.get("id")
    kind = body.get("kind")
    name = body.get("name")
    config = body.get("config")
    if not isinstance(cid, str) or not re.match(r"^[a-z0-9_-]{1,64}$", cid):
        return "渠道 id 只能用小写字母、数字、- 与 _（1–64 位）"
    if kind not in CHANNEL_KINDS:
        return "渠道类型只能是 webhook / feishu / wecom / email"
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        return "渠道名称必填且最长 64 字"
    if not isinstance(config, dict):
        return "config 必须是对象"
    if kind in ("webhook", "feishu", "wecom"):
        if set(config) - {"url_ref", "headers"}:
            return "webhook/飞书/企业微信渠道只接受 url_ref（环境变量名）"
        ref = config.get("url_ref")
        if not isinstance(ref, str) or not ENV_REF_RE.match(ref):
            return "url_ref 必须是环境变量名（大写字母开头，只含大写字母、数字、下划线）；不保存明文 URL"
        headers = config.get("headers")
        if headers is not None:
            if not isinstance(headers, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()
            ):
                return "headers 必须是字符串键值对"
            if any(k.lower() in ("authorization", "cookie") for k in headers):
                return "headers 不接受认证头（凭据只走环境变量）"
    else:
        allowed = {"host", "port", "username", "password_ref", "from", "to", "tls"}
        if set(config) - allowed:
            return "邮件渠道配置包含未知字段"
        host = config.get("host")
        port = config.get("port", 465)
        sender = config.get("from")
        ref = config.get("password_ref")
        if not isinstance(host, str) or not host.strip() or any(c.isspace() for c in host):
            return "邮件渠道 host 必填"
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
            return "邮件渠道 port 必须是 1–65535 的整数"
        if not isinstance(sender, str) or not EMAIL_RE.match(sender):
            return "邮件渠道 from 必须是邮箱地址"
        if not isinstance(ref, str) or not ENV_REF_RE.match(ref):
            return "邮件渠道 password_ref 必须是环境变量名；不保存明文口令"
        if config.get("tls", "ssl") not in ("ssl", "starttls", "none"):
            return "邮件渠道 tls 只能是 ssl / starttls / none"
        recipients = config.get("to", [])
        if not isinstance(recipients, list) or any(
            not isinstance(item, str) or not EMAIL_RE.match(item) for item in recipients
        ):
            return "邮件渠道 to 必须是邮箱地址数组"
    return None


def validate_rule_payload(body: dict[str, Any], channel_ids: set[str]) -> str | None:
    rid = body.get("id")
    kind = body.get("kind")
    name = body.get("name")
    if not isinstance(rid, str) or not re.match(r"^[a-z0-9_-]{1,64}$", rid):
        return "规则 id 只能用小写字母、数字、- 与 _（1–64 位）"
    if kind not in RULE_KINDS:
        return "规则类型非法"
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        return "规则名称必填且最长 64 字"
    config = body.get("config", {})
    if config is None:
        config = {}
    if not isinstance(config, dict):
        return "config 必须是对象"
    channels = body.get("channel_ids", [])
    if not isinstance(channels, list) or any(not isinstance(item, str) for item in channels):
        return "channel_ids 必须是数组"
    missing = [item for item in channels if item not in channel_ids]
    if missing:
        return "通知渠道不存在：" + "、".join(missing)
    recipients = body.get("recipients", [])
    if not isinstance(recipients, list) or any(
        not isinstance(item, str) or not EMAIL_RE.match(item) for item in recipients
    ):
        return "recipients 必须是邮箱地址数组"
    roles = body.get("subscriber_roles", [])
    valid_roles = {"platform_admin", "ops", "cost_admin", "internal_readonly"}
    if not isinstance(roles, list) or any(item not in valid_roles for item in roles):
        return "subscriber_roles 只能包含内部角色"
    if kind == "quota_threshold":
        thresholds = config.get("thresholds", [50, 80, 100])
        if not isinstance(thresholds, list) or not thresholds:
            return "thresholds 必须是非空数组"
        for item in thresholds:
            if not isinstance(item, (int, float)) or not (1 <= item <= 1000):
                return "thresholds 每项必须在 1–1000 之间"
    if "enabled" in config and not isinstance(config["enabled"], bool) and kind in (
        "onboarding_failure",
        "tracking_failure",
    ):
        return "config.enabled 必须是布尔值"
    if kind == "onboarding_failure":
        thresholds = config.get("thresholds", {"attempts": 1})
        if isinstance(thresholds, dict):
            attempts = thresholds.get("attempts", 1)
            if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
                return "config.thresholds.attempts 必须是正整数"
        elif isinstance(thresholds, list):
            if not thresholds:
                return "thresholds 必须是非空数组"
            for item in thresholds:
                if not isinstance(item, int) or isinstance(item, bool) or not (1 <= item <= 1000):
                    return "thresholds 每项必须是 1–1000 的整数"
        else:
            return "config.thresholds 必须是对象或数组"
    if kind == "tracking_failure":
        for field in ("consecutive_failures", "parse_failures", "analysis_unavailable"):
            if field in config:
                value = config[field]
                if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                    return f"config.{field} 必须是正整数"
    for field in (
        "day_over_day_percent",
        "key_spike_percent",
        "price_change_percent",
        "consecutive_5xx",
        "ttft_degradation_percent",
        "key_expiry_days",
        "upstream_rotation_days",
    ):
        if field in config:
            value = config[field]
            if not isinstance(value, (int, float)) or value < 0:
                return f"config.{field} 必须是非负数"
    if "circuit_open" in config and not isinstance(config["circuit_open"], bool):
        return "config.circuit_open 必须是布尔值"
    return None


def _ensure_rule_kind_schema(conn: sqlite3.Connection) -> None:
    """老库 alert_rules 的 kind CHECK 只含 5 类；按需原地重建表放开新规则类型，保留已有规则。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='alert_rules'"
    ).fetchone()
    if row is None:
        return
    existing_sql = str(row[0] or "")
    if all("'" + kind + "'" in existing_sql for kind in RULE_KINDS):
        return
    kinds_sql = ", ".join("'" + kind + "'" for kind in RULE_KINDS)
    columns = (
        "id, kind, name, enabled, config_json, channel_ids_json, recipients_json, "
        "subscriber_roles_json, updated_by, updated_at"
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "CREATE TABLE alert_rules_migrated ("
            " id TEXT PRIMARY KEY,"
            f" kind TEXT NOT NULL CHECK(kind IN ({kinds_sql})),"
            " name TEXT NOT NULL,"
            " enabled INTEGER NOT NULL DEFAULT 1,"
            " config_json TEXT NOT NULL DEFAULT '{}',"
            " channel_ids_json TEXT NOT NULL DEFAULT '[]',"
            " recipients_json TEXT NOT NULL DEFAULT '[]',"
            " subscriber_roles_json TEXT NOT NULL DEFAULT '[]',"
            " updated_by TEXT,"
            " updated_at TEXT NOT NULL)"
        )
        conn.execute(
            f"INSERT INTO alert_rules_migrated ({columns}) SELECT {columns} FROM alert_rules"
        )
        conn.execute("DROP TABLE alert_rules")
        conn.execute("ALTER TABLE alert_rules_migrated RENAME TO alert_rules")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _ensure_default_rules(conn: sqlite3.Connection) -> None:
    _ensure_rule_kind_schema(conn)
    now = _iso()
    for rid, kind, name in DEFAULT_RULES:
        existing = conn.execute("SELECT 1 FROM alert_rules WHERE id=?", (rid,)).fetchone()
        if existing is not None:
            continue
        # 默认规则不绑定渠道；配置了渠道后再由管理员指定。配额阈值默认开启，其余也默认开启（无渠道只落事件）。
        conn.execute(
            "INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, "
            "recipients_json, subscriber_roles_json, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                rid,
                kind,
                name,
                1,
                json.dumps(DEFAULT_CONFIGS[kind], ensure_ascii=False),
                "[]",
                "[]",
                "[]",
                "system",
                now,
            ),
        )


# ─── 通知发送 ────────────────────────────────────────────────────────────────


def _send_http_webhook(kind: str, url: str, headers: dict[str, str], event: dict[str, Any]) -> None:
    title = str(event.get("title") or "")
    lines = [f"[{event.get('severity', 'info')}] {title}"]
    detail = event.get("detail")
    if isinstance(detail, dict):
        for key, value in detail.items():
            if key in ("recipients",):
                continue
            lines.append(f"{key}: {value}")
    text = "\n".join(lines)[:2000]
    if kind == "feishu":
        payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
    elif kind == "wecom":
        payload = {"msgtype": "text", "text": {"content": text}}
    else:
        payload = {
            "event": "aigateway.alert",
            "kind": event.get("kind"),
            "severity": event.get("severity"),
            "title": title,
            "detail": detail if isinstance(detail, dict) else {},
            "ts": event.get("ts"),
        }
    req_headers = {"Content-Type": "application/json", **headers}
    with httpx.Client(timeout=3.0, trust_env=False) as client:
        resp = client.post(url, json=payload, headers=req_headers)
    if resp.status_code >= 400:
        raise RuntimeError(f"http_{resp.status_code}")


def _send_email(config: dict[str, Any], recipients: list[str], event: dict[str, Any]) -> None:
    password = os.environ.get(str(config.get("password_ref") or ""), "")
    if not password:
        raise RuntimeError("smtp_password_not_configured")
    targets: list[str] = []
    seen: set[str] = set()
    for item in list(config.get("to") or []) + recipients:
        if isinstance(item, str) and item not in seen:
            seen.add(item)
            targets.append(item)
    if not targets:
        raise RuntimeError("no_recipients")
    msg = EmailMessage()
    msg["Subject"] = f"[AI Gateway] {event.get('title', '告警')}"[:200]
    msg["From"] = config.get("from")
    msg["To"] = ", ".join(targets)
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    body = [str(event.get("title") or "")]
    for key, value in detail.items():
        if key != "recipients":
            body.append(f"{key}: {value}")
    msg.set_content("\n".join(body)[:4000])
    host = str(config.get("host"))
    port = int(config.get("port", 465))
    tls = config.get("tls", "ssl")
    username = str(config.get("username") or config.get("from") or "")
    if tls == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=5, context=ssl.create_default_context()) as smtp:
            if username and config.get("username"):
                smtp.login(username, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=5) as smtp:
            if tls == "starttls":
                smtp.starttls(context=ssl.create_default_context())
            if username and config.get("username"):
                smtp.login(username, password)
            smtp.send_message(msg)


def _system_mail_store(admin_db: str | None) -> Any | None:
    db = admin_db
    if not db:
        try:
            db = _main().ADMIN_DB
        except Exception:  # noqa: BLE001
            db = None
    if not db:
        return None
    try:
        from server.onboarding import mail

        return mail.onboarding_store_for(None, str(db))
    except Exception:  # noqa: BLE001
        return None


def _system_mail_recipients(config: dict[str, Any], extra: list[str]) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()
    for item in list(config.get("to") or []) + list(extra):
        if not isinstance(item, str):
            continue
        candidate = item.strip().lower()
        if not EMAIL_RE.match(candidate) or candidate in seen:
            continue
        seen.add(candidate)
        targets.append(candidate)
    return targets


def _deliver_email_via_system_mail(
    store: Any, config: dict[str, Any], extra_recipients: list[str], event: dict[str, Any],
) -> str | None:
    from server.onboarding import mail

    targets = _system_mail_recipients(config, extra_recipients)
    if not targets:
        return "no_recipients"
    title = str(event.get("title") or "告警")
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    safe_detail = {key: value for key, value in detail.items() if key != "recipients"}
    related_id = str(event.get("id")) if event.get("id") is not None else None
    try:
        for recipient in targets:
            mail.enqueue_alert(store, recipient, title, safe_detail, related_id=related_id)
    except mail.MailServiceError as exc:
        return exc.code
    except Exception:  # noqa: BLE001 - 失败只回稳定错误码
        return "mail_enqueue_failed"
    return None


def deliver_once(
    channel: dict[str, Any], event: dict[str, Any], *, admin_db: str | None = None,
) -> str | None:
    """发一次；成功返回 None，失败返回错误码（不含任何敏感值）。

    系统邮件启用且可用时，邮件渠道走统一系统邮件入队；未启用/密钥不可用回退旧渠道。
    """
    kind = channel["kind"]
    config = channel.get("config") or {}
    extra_recipients = []
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    raw_recipients = detail.get("recipients") if isinstance(detail, dict) else None
    if isinstance(raw_recipients, list):
        extra_recipients = [item for item in raw_recipients if isinstance(item, str) and EMAIL_RE.match(item)]
    try:
        if kind == "email":
            store = _system_mail_store(admin_db)
            if store is not None:
                from server.onboarding import mail

                if mail.system_mail_ready(store):
                    return _deliver_email_via_system_mail(store, config, extra_recipients, event)
            _send_email(config, extra_recipients, event)
        else:
            ref = str(config.get("url_ref") or "")
            url = os.environ.get(ref, "")
            if not url:
                return "url_env_not_configured"
            _send_http_webhook(kind, url, config.get("headers") or {}, event)
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__ if not str(exc) else str(exc)[:80]
    return None


def _dispatch_event(admin_db: str, event_id: int, rule: dict[str, Any], channels: list[dict[str, Any]], event: dict[str, Any]) -> None:
    conn = _admin_conn(admin_db, write=True)
    if conn is None:
        return
    try:
        for channel in channels:
            attempts = 0
            error: str | None = None
            while attempts < 3:
                attempts += 1
                error = deliver_once(channel, event, admin_db=admin_db)
                if error is None:
                    break
            target = ""
            config = channel.get("config") or {}
            if channel["kind"] == "email":
                target = ",".join(list(config.get("to") or []) + list((event.get("detail") or {}).get("recipients") or []))[:200]
            else:
                target = str(config.get("url_ref") or "")[:80]
            conn.execute(
                "INSERT INTO alert_deliveries (ts, event_id, channel_id, channel_kind, target, ok, attempts, error) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (_iso(), event_id, channel["id"], channel["kind"], target, 1 if error is None else 0, attempts, error),
            )
    except sqlite3.Error:
        pass
    finally:
        conn.close()


# ─── 评估 ────────────────────────────────────────────────────────────────────


def _load_rules(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [_rule_public(row) for row in conn.execute("SELECT * FROM alert_rules ORDER BY id").fetchall()]


def _load_channels(conn: sqlite3.Connection, *, redact_headers: bool = True) -> list[dict[str, Any]]:
    return [
        _channel_public(row, redact_headers=redact_headers)
        for row in conn.execute("SELECT * FROM notification_channels ORDER BY id").fetchall()
    ]


def _load_silences(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        {
            "id": row["id"],
            "reason": row["reason"],
            "starts_at": row["starts_at"],
            "ends_at": row["ends_at"],
            "kinds": _json_col(row["kinds_json"], []),
            "created_by": row["created_by"],
            "created_at": row["created_at"],
        }
        for row in conn.execute("SELECT * FROM alert_silences ORDER BY starts_at DESC").fetchall()
    ]


def _load_events(
    conn: sqlite3.Connection,
    limit: int = 20,
    *,
    rule_id: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    where: list[str] = []
    args: list[Any] = []
    if rule_id:
        where.append("rule_id = ?")
        args.append(str(rule_id))
    if kind:
        where.append("kind = ?")
        args.append(str(kind))
    sql = "SELECT * FROM alert_events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    return [_event_public(row) for row in conn.execute(sql, [*args, int(limit)]).fetchall()]


def _active_silence(conn: sqlite3.Connection, kind: str, now: datetime) -> sqlite3.Row | None:
    for row in conn.execute("SELECT * FROM alert_silences ORDER BY ends_at DESC").fetchall():
        starts = _parse_iso(row["starts_at"])
        ends = _parse_iso(row["ends_at"])
        if starts is None or ends is None:
            continue
        if not (starts <= now <= ends):
            continue
        kinds = _json_col(row["kinds_json"], [])
        if not kinds or kind in kinds:
            return row
    return None


def _create_event(
    conn: sqlite3.Connection,
    *,
    rule_id: str | None,
    kind: str,
    severity: str,
    title: str,
    detail: dict[str, Any],
    dedupe_key: str | None,
    now: datetime,
) -> dict[str, Any] | None:
    if dedupe_key:
        existing = conn.execute(
            "SELECT 1 FROM alert_events WHERE dedupe_key=? LIMIT 1", (dedupe_key,)
        ).fetchone()
        if existing is not None:
            return None
    cur = conn.execute(
        "INSERT INTO alert_events (ts, rule_id, kind, severity, title, detail_json, dedupe_key, status) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (_iso(now), rule_id, kind, severity, title[:200], json.dumps(detail, ensure_ascii=False), dedupe_key, "open"),
    )
    event_id = int(cur.lastrowid)
    return {
        "id": event_id,
        "ts": _iso(now),
        "rule_id": rule_id,
        "kind": kind,
        "severity": severity,
        "title": title[:200],
        "detail": detail,
        "dedupe_key": dedupe_key,
        "status": "open",
    }


def _org_contact_emails(main: Any, policy: dict[str, Any]) -> list[str]:
    conn = _ro(main.KEYS_DB)
    if conn is None:
        return []
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(organizations)").fetchall()}
        if "contact_email" not in cols:
            return []
        kind = policy.get("scope_kind")
        scope_id = policy.get("scope_id")
        tables = {
            str(item[0])
            for item in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if kind == "org":
            row = conn.execute(
                "SELECT contact_email FROM organizations WHERE id=?", (scope_id,)
            ).fetchone()
        elif kind == "team" and "teams" in tables:
            row = conn.execute(
                "SELECT o.contact_email FROM teams t JOIN organizations o ON o.id = t.organization_id WHERE t.id = ?",
                (scope_id,),
            ).fetchone()
        elif kind == "project" and "projects" in tables and "teams" in tables:
            row = conn.execute(
                "SELECT o.contact_email FROM projects p JOIN teams t ON t.id = p.team_id "
                "JOIN organizations o ON o.id = t.organization_id WHERE p.id = ?",
                (scope_id,),
            ).fetchone()
        elif kind == "user" and "organization_memberships" in tables:
            row = conn.execute(
                "SELECT o.contact_email FROM organization_memberships m "
                "JOIN organizations o ON o.id = m.organization_id "
                "WHERE m.user_id = ? AND m.enabled = 1 AND o.enabled = 1 ORDER BY m.organization_id LIMIT 1",
                (scope_id,),
            ).fetchone()
        elif kind == "agent" and "virtual_keys" in tables:
            row = conn.execute(
                "SELECT o.contact_email FROM virtual_keys k "
                "LEFT JOIN teams t ON t.id = k.team_id "
                "JOIN organizations o ON o.id = COALESCE(k.organization_id, t.organization_id) "
                "WHERE k.agent_id = ? LIMIT 1",
                (scope_id,),
            ).fetchone()
        elif kind == "key":
            row = conn.execute(
                "SELECT o.contact_email FROM virtual_keys k "
                "LEFT JOIN teams t ON t.id = k.team_id "
                "JOIN organizations o ON o.id = COALESCE(k.organization_id, t.organization_id) WHERE k.id = ?",
                (scope_id,),
            ).fetchone()
        else:
            row = None
        if row is None:
            return []
        email = row["contact_email"]
        return [email] if isinstance(email, str) and EMAIL_RE.match(email) else []
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _event_recipients(conn: sqlite3.Connection, rule: dict[str, Any] | None, extra: list[str]) -> list[str]:
    values = list(extra)
    if rule is not None:
        values.extend(rule.get("recipients") or [])
        roles = set(rule.get("subscriber_roles") or [])
        if roles:
            perm_conn = _ro(_main().ADMIN_DB)
            if perm_conn is not None:
                try:
                    rows = perm_conn.execute(
                        "SELECT r.role, a.login_name FROM admin_account_roles r "
                        "JOIN admin_accounts a ON a.id = r.account_id WHERE a.status='active'"
                    ).fetchall()
                    for row in rows:
                        if row["role"] in roles and EMAIL_RE.match(str(row["login_name"] or "")):
                            values.append(str(row["login_name"]))
                except sqlite3.Error:
                    pass
                finally:
                    perm_conn.close()
    seen: list[str] = []
    for item in values:
        if isinstance(item, str) and item not in seen:
            seen.append(item)
    return seen


_EMAIL_TEXT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SENSITIVE_TEXT_RE = re.compile(
    r"(?i)((?:[A-Za-z0-9]+[_-])*(?:password|passwd|pwd|token|secret|api[_-]?key|apikey|authorization|cookie|session|credential)"
    r"[\"\'\s:=-]+)([A-Za-z0-9._~+/=-]{2,})"
)
_BEARER_TEXT_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{2,}")


def _redact_text(raw: Any, limit: int = 240) -> str:
    """告警明细脱敏：去掉邮箱、令牌/口令等敏感值，并截断过长文本。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _EMAIL_TEXT_RE.sub("[已脱敏邮箱]", text)
    text = _BEARER_TEXT_RE.sub(lambda m: m.group(1) + "[已脱敏]", text)
    text = _SENSITIVE_TEXT_RE.sub(lambda m: m.group(1) + "[已脱敏]", text)
    if len(text) > limit:
        text = text[: max(1, limit - 1)] + "…"
    return text


def _table_names(conn: sqlite3.Connection) -> set[str]:
    try:
        return {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    except sqlite3.Error:
        return set()


def _onboarding_thresholds(config: dict[str, Any]) -> list[int]:
    raw = config.get("thresholds", {"attempts": 1})
    if isinstance(raw, dict):
        raw = [raw.get("attempts", 1)]
    if not isinstance(raw, list):
        raw = [1]
    thresholds: list[int] = []
    for item in raw:
        if isinstance(item, int) and not isinstance(item, bool) and item >= 1 and item not in thresholds:
            thresholds.append(item)
    return sorted(thresholds) or [1]


def _evaluate_onboarding_failure(main: Any, config: dict[str, Any], emit: Any, now: datetime, conn: sqlite3.Connection) -> None:
    """M17.14 入驻任务失败：扫描 admin_onboarding_jobs，按 job + attempts/updated_at 去重。"""
    if not config.get("enabled", True):
        return
    if "admin_onboarding_jobs" not in _table_names(conn):
        return
    thresholds = _onboarding_thresholds(config)
    try:
        rows = conn.execute(
            "SELECT id, source_kind, source_id, attempts, last_error, updated_at "
            "FROM admin_onboarding_jobs WHERE status='failed' ORDER BY updated_at DESC, id DESC LIMIT 200"
        ).fetchall()
    except sqlite3.Error:
        return
    for row in rows:
        attempts = int(row["attempts"] or 0)
        updated_at = str(row["updated_at"] or "")
        job_id = str(row["id"])
        source_kind = str(row["source_kind"] or "")
        for threshold in thresholds:
            if attempts < threshold:
                continue
            dedupe = f"onboarding:{job_id}:{attempts}:{updated_at}:{threshold}"
            detail = {
                "metric": "onboarding_job_failed",
                "job_id": job_id,
                "source_kind": source_kind,
                "source_id": _redact_text(row["source_id"], 80),
                "attempts": attempts,
                "threshold": threshold,
                "updated_at": updated_at,
                "last_error": _redact_text(row["last_error"], 200),
            }
            emit(
                "onboarding_failure",
                "critical" if attempts >= 3 else "warning",
                f"入驻任务失败：{source_kind or '未知来源'} {job_id}（已尝试 {attempts} 次）",
                detail,
                dedupe,
            )


def _tracking_error_is_parse(error: str | None) -> bool:
    text = str(error or "").strip().lower()
    return any(
        text.startswith(prefix)
        for prefix in ("parse_error", "parse_failed", "unsupported_content", "empty_content", "extract_")
    )


def _evaluate_tracking_failure(main: Any, config: dict[str, Any], emit: Any, now: datetime, conn: sqlite3.Connection) -> None:
    """M15.10 上游跟踪失败：来源连续抓取失败、解析失败、分析不可用连续达阈值时告警。"""
    if not config.get("enabled", True):
        return
    tables = _table_names(conn)
    if not {"tracking_runs", "tracking_run_items"} <= tables:
        return
    fail_threshold = int(config.get("consecutive_failures") or 3)
    parse_threshold = int(config.get("parse_failures") or 1)
    analysis_threshold = int(config.get("analysis_unavailable") or 3)

    try:
        rows = conn.execute(
            "SELECT ri.provider_id, ri.source_id, ri.status, ri.error, ri.run_id, "
            "r.started_at, r.trigger FROM tracking_run_items ri "
            "JOIN tracking_runs r ON r.run_id = ri.run_id "
            "ORDER BY r.started_at DESC, r.rowid DESC, ri.rowid DESC LIMIT 2000"
        ).fetchall()
    except sqlite3.Error:
        rows = []
    streaks: dict[tuple[str, str], dict[str, Any]] = {}
    parse_state: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["provider_id"]), str(row["source_id"]))
        failed = str(row["status"]) == "failed"
        state = streaks.setdefault(
            key,
            {"done": False, "count": 0, "start_run": None, "error": None, "trigger": ""},
        )
        if not state["done"]:
            if failed:
                state["count"] += 1
                state["start_run"] = str(row["run_id"])
                state["error"] = row["error"]
                state["trigger"] = str(row["trigger"] or "")
            else:
                state["done"] = True
        parse = parse_state.setdefault(key, {"done": False, "count": 0, "start_run": None, "error": None})
        if not parse["done"]:
            if failed and _tracking_error_is_parse(row["error"]):
                parse["count"] += 1
                parse["start_run"] = str(row["run_id"])
                parse["error"] = row["error"]
            else:
                parse["done"] = True

    for (provider_id, source_id), state in sorted(parse_state.items()):
        if state["count"] < parse_threshold:
            continue
        emit(
            "tracking_failure",
            "warning",
            f"上游跟踪解析失败：{provider_id}/{source_id} 连续 {state['count']} 次",
            {
                "metric": "parse_failure",
                "provider_id": provider_id,
                "source_id": source_id,
                "parse_failures": state["count"],
                "threshold": parse_threshold,
                "run_id": state["start_run"],
                "error": _redact_text(state["error"], 200),
            },
            f"tracking:parse:{provider_id}:{source_id}:{state['start_run']}",
        )
    for (provider_id, source_id), state in sorted(streaks.items()):
        if state["count"] < fail_threshold:
            continue
        emit(
            "tracking_failure",
            "critical",
            f"上游跟踪连续失败：{provider_id}/{source_id} 连续 {state['count']} 次",
            {
                "metric": "consecutive_failures",
                "provider_id": provider_id,
                "source_id": source_id,
                "consecutive_failures": state["count"],
                "threshold": fail_threshold,
                "run_id": state["start_run"],
                "trigger": state["trigger"],
                "error": _redact_text(state["error"], 200),
            },
            f"tracking:fail:{provider_id}:{source_id}:{state['start_run']}",
        )

    if "tracking_events" not in tables:
        return
    try:
        events = conn.execute(
            "SELECT id, event, detail_json FROM tracking_events "
            "WHERE event IN ('analysis_unavailable', 'analysis_llm') ORDER BY id DESC LIMIT 2000"
        ).fetchall()
    except sqlite3.Error:
        events = []
    analysis: dict[tuple[str, str], dict[str, Any]] = {}
    for row in events:
        detail = _json_col(row["detail_json"], {})
        provider_id = str(detail.get("provider_id") or "")
        source_id = str(detail.get("source_id") or "")
        if not provider_id or not source_id:
            continue
        key = (provider_id, source_id)
        state = analysis.setdefault(key, {"done": False, "count": 0, "start_id": None, "run_id": None, "reason": None})
        if state["done"]:
            continue
        if str(row["event"]) == "analysis_llm":
            state["done"] = True
            continue
        state["count"] += 1
        state["start_id"] = int(row["id"])
        state["run_id"] = detail.get("run_id")
        state["reason"] = detail.get("fallback_reason")
    for (provider_id, source_id), state in sorted(analysis.items()):
        if state["count"] < analysis_threshold:
            continue
        emit(
            "tracking_failure",
            "warning",
            f"上游跟踪分析不可用：{provider_id}/{source_id} 连续 {state['count']} 次",
            {
                "metric": "analysis_unavailable",
                "provider_id": provider_id,
                "source_id": source_id,
                "analysis_unavailable": state["count"],
                "threshold": analysis_threshold,
                "run_id": state["run_id"],
                "fallback_reason": _redact_text(state["reason"], 200),
            },
            f"tracking:analysis:{provider_id}:{source_id}:{state['start_id']}",
        )


def evaluate_all(main: Any, *, only_kinds: tuple[str, ...] | list[str] | None = None) -> dict[str, Any]:
    admin_db = main.ADMIN_DB
    conn = _admin_conn(admin_db, write=True)
    if conn is None:
        return {"created": [], "evaluated": 0}
    created: list[dict[str, Any]] = []
    allowed_kinds = set(only_kinds) if only_kinds is not None else None
    try:
        _ensure_default_rules(conn)
        rules = _load_rules(conn)
        channels = {item["id"]: item for item in _load_channels(conn, redact_headers=False)}
        enabled_channels = [item for item in channels.values() if item["enabled"]]
        by_kind: dict[str, list[dict[str, Any]]] = {}
        for rule in rules:
            if not rule["enabled"]:
                continue
            if allowed_kinds is not None and rule["kind"] not in allowed_kinds:
                continue
            by_kind.setdefault(rule["kind"], []).append(rule)
        now = _now()

        def emit(kind: str, severity: str, title: str, detail: dict[str, Any], dedupe: str | None, extra_recipients: list[str] | None = None) -> None:
            rules_for_kind = by_kind.get(kind, [])
            if not rules_for_kind:
                return
            for rule in rules_for_kind:
                recipients = _event_recipients(conn, rule, extra_recipients or [])
                detail_with = dict(detail)
                if recipients:
                    detail_with["recipients"] = recipients
                silenced = _active_silence(conn, kind, now)
                if silenced is not None:
                    detail_with["silenced"] = True
                    detail_with["silence_reason"] = silenced["reason"]
                event = _create_event(
                    conn,
                    rule_id=rule["id"],
                    kind=kind,
                    severity=severity,
                    title=title,
                    detail=detail_with,
                    dedupe_key=dedupe,
                    now=now,
                )
                if event is None:
                    continue
                created.append(event)
                if silenced is None:
                    target_channels = [channels[cid] for cid in rule.get("channel_ids") or [] if cid in channels and channels[cid]["enabled"]]
                    if not rule.get("channel_ids"):
                        target_channels = enabled_channels
                    if target_channels:
                        _dispatch_event(admin_db, event["id"], rule, target_channels, event)

        # 1) 配额阈值告警（M11.1）
        quota_policies = catalog_governance.read_quotas(main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB)
        for policy in quota_policies:
            percent = policy.get("used_percent")
            if percent is None:
                continue
            for rule in by_kind.get("quota_threshold", []):
                thresholds = (rule.get("config") or {}).get("thresholds") or [50, 80, 100]
                for threshold in sorted(thresholds, reverse=True):
                    if percent < threshold:
                        continue
                    period = policy.get("period") or "month"
                    bucket = _quota_bucket(period)
                    dedupe = f"quota:{policy['scope_kind']}:{policy['scope_id']}:{period}:{bucket}:{threshold}"
                    emit(
                        "quota_threshold",
                        "critical" if threshold >= 100 else "warning",
                        f"配额到达 {threshold}%：{policy['scope_kind']}/{policy['scope_id']}",
                        {
                            "scope_kind": policy["scope_kind"],
                            "scope_id": policy["scope_id"],
                            "period": period,
                            "threshold": threshold,
                            "used_percent": percent,
                            "usage": policy.get("usage"),
                            "limit_mode": policy.get("limit_mode"),
                        },
                        dedupe,
                        _org_contact_emails(main, policy),
                    )
                    break

        # 2) 成本异常（M5.8 / M11.2）
        for rule in by_kind.get("cost_anomaly", []):
            config = {**DEFAULT_CONFIGS["cost_anomaly"], **(rule.get("config") or {})}
            _evaluate_cost_anomaly(main, config, emit, now, conn)
        # 3) 上游故障（M11.3）
        for rule in by_kind.get("upstream_failure", []):
            config = {**DEFAULT_CONFIGS["upstream_failure"], **(rule.get("config") or {})}
            _evaluate_upstream_failure(main, config, emit, now)
        # 4) 凭证到期（M11.4）
        for rule in by_kind.get("credential_expiry", []):
            config = {**DEFAULT_CONFIGS["credential_expiry"], **(rule.get("config") or {})}
            _evaluate_credential_expiry(main, config, emit, now)
        # 5) 入驻任务失败（M17.14）
        for rule in by_kind.get("onboarding_failure", []):
            config = {**DEFAULT_CONFIGS["onboarding_failure"], **(rule.get("config") or {})}
            _evaluate_onboarding_failure(main, config, emit, now, conn)
        # 6) 上游跟踪失败 / 分析不可用（M15.10）
        for rule in by_kind.get("tracking_failure", []):
            config = {**DEFAULT_CONFIGS["tracking_failure"], **(rule.get("config") or {})}
            _evaluate_tracking_failure(main, config, emit, now, conn)
    except sqlite3.Error as exc:
        return {"created": created, "error": type(exc).__name__}
    finally:
        conn.close()
    return {"created": created, "evaluated": len(created)}


def _quota_bucket(period: str) -> str:
    now = _now()
    if period == "day":
        return now.strftime("%Y-%m-%d")
    if period == "month":
        return now.strftime("%Y-%m")
    return "total"


def _evaluate_cost_anomaly(main: Any, config: dict[str, Any], emit: Any, now: datetime, conn: sqlite3.Connection) -> None:
    usage = _ro(main.USAGE_DB)
    if usage is not None:
        try:
            rows = usage.execute(
                "SELECT day, COALESCE(SUM(tokens_in+tokens_out),0) AS tokens, COALESCE(SUM(calls),0) AS calls "
                "FROM usage_daily GROUP BY day ORDER BY day DESC LIMIT 2"
            ).fetchall()
            if len(rows) == 2:
                today_tokens = int(rows[0]["tokens"] or 0)
                prev_tokens = int(rows[1]["tokens"] or 0)
                threshold = float(config.get("day_over_day_percent") or 100)
                if prev_tokens > 0 and today_tokens > 0:
                    increase = (today_tokens - prev_tokens) * 100.0 / prev_tokens
                    if increase >= threshold:
                        emit(
                            "cost_anomaly",
                            "warning",
                            f"今日令牌数日环比上升 {increase:.0f}%（{prev_tokens} → {today_tokens}）",
                            {"metric": "tokens_day_over_day", "previous": prev_tokens, "current": today_tokens, "percent": round(increase, 2)},
                            f"cost:day:{rows[0]['day']}",
                        )
            key_rows = usage.execute(
                "SELECT day, virtual_key_id, COALESCE(SUM(tokens_in+tokens_out),0) AS tokens "
                "FROM usage_daily GROUP BY day, virtual_key_id ORDER BY day DESC"
            ).fetchall()
            by_key: dict[str, list[sqlite3.Row]] = {}
            for row in key_rows:
                by_key.setdefault(str(row["virtual_key_id"]), []).append(row)
            key_threshold = float(config.get("key_spike_percent") or 200)
            for key_id, items in by_key.items():
                if len(items) < 2:
                    continue
                current = int(items[0]["tokens"] or 0)
                previous = int(items[1]["tokens"] or 0)
                if previous > 0 and current > 0:
                    increase = (current - previous) * 100.0 / previous
                    if increase >= key_threshold:
                        emit(
                            "cost_anomaly",
                            "warning",
                            f"密钥 {key_id} 单日令牌突增 {increase:.0f}%",
                            {"metric": "key_spike", "virtual_key_id": key_id, "previous": previous, "current": current, "percent": round(increase, 2)},
                            f"cost:key:{key_id}:{items[0]['day']}",
                        )
        except sqlite3.Error:
            pass
        finally:
            usage.close()
    # 单价异常：管理库 model_prices 最近两个版本的同模型费率变化超过阈值
    admin = _ro(main.ADMIN_DB)
    if admin is not None:
        try:
            rows = admin.execute(
                "SELECT id, model, version, input_price_micros, output_price_micros, cache_read_price_micros, created_at "
                "FROM model_prices ORDER BY id, version ASC"
            ).fetchall()
            by_id: dict[str, list[sqlite3.Row]] = {}
            for row in rows:
                by_id.setdefault(str(row["id"]), []).append(row)
            threshold = float(config.get("price_change_percent") or 50)
            for price_id, versions in by_id.items():
                if len(versions) < 2:
                    continue
                prev, cur = versions[-2], versions[-1]
                for field in ("input_price_micros", "output_price_micros", "cache_read_price_micros"):
                    old = int(prev[field] or 0)
                    new = int(cur[field] or 0)
                    if old > 0 and new != old:
                        change = abs(new - old) * 100.0 / old
                        if change >= threshold:
                            emit(
                                "cost_anomaly",
                                "warning",
                                f"单价异常：{price_id} 的 {field} 变化 {change:.0f}%（v{prev['version']} → v{cur['version']}）",
                                {"metric": "unit_price_change", "price_id": price_id, "model": cur["model"], "field": field, "previous": old, "current": new, "percent": round(change, 2)},
                                f"cost:price:{price_id}:{cur['version']}",
                            )
                            break
        except sqlite3.Error:
            pass
        finally:
            admin.close()


def _evaluate_upstream_failure(main: Any, config: dict[str, Any], emit: Any, now: datetime) -> None:
    gateway = None
    if main.GATEWAY_ADMIN_TOKEN:
        try:
            with httpx.Client(timeout=3.0, trust_env=False) as client:
                resp = client.get(
                    f"{main.GATEWAY_BASE_URL}/admin/circuits",
                    headers={"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}"},
                )
                if resp.status_code < 400:
                    gateway = resp.json()
        except Exception:  # noqa: BLE001
            gateway = None
    if isinstance(gateway, dict) and config.get("circuit_open", True):
        for circuit in gateway.get("circuits") or []:
            if circuit.get("state") == "open":
                key = str(circuit.get("key") or "unknown")
                emit(
                    "upstream_failure",
                    "critical",
                    f"熔断打开：{key}",
                    {"metric": "circuit_open", "circuit_key": key, "opened_at": circuit.get("opened_at"), "consecutive_failures": circuit.get("consecutive_failures")},
                    f"upstream:circuit:{key}:{circuit.get('opened_at') or _iso(now)}",
                )
    usage = _ro(main.USAGE_DB)
    if usage is None:
        return
    try:
        since_hour = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_baseline = (now - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        threshold = int(config.get("consecutive_5xx") or 5)
        # 只看每个接入方最近 threshold 条调用是否全部 5xx：中间夹着一次成功就不算「连续」。
        rows = usage.execute(
            "SELECT provider, status_code FROM ("
            "  SELECT COALESCE(provider,'unknown') AS provider, status_code, ROW_NUMBER() OVER ("
            "    PARTITION BY COALESCE(provider,'unknown') ORDER BY ts DESC, request_id DESC"
            "  ) AS rn FROM usage_events WHERE ts >= ?"
            ") WHERE rn <= ?",
            (since_hour, threshold),
        ).fetchall()
        by_provider: dict[str, list[int]] = {}
        for row in rows:
            by_provider.setdefault(str(row["provider"]), []).append(int(row["status_code"] or 0))
        for provider, codes in sorted(by_provider.items()):
            if len(codes) >= threshold and all(code >= 500 for code in codes[:threshold]):
                emit(
                    "upstream_failure",
                    "critical",
                    f"上游 {provider} 最近一小时连续 5xx {len(codes)} 次",
                    {"metric": "consecutive_5xx", "provider": provider, "count": len(codes), "threshold": threshold},
                    f"upstream:5xx:{provider}:{now.strftime('%Y-%m-%dT%H')}",
                )
        pct = float(config.get("ttft_degradation_percent") or 100)
        ttft_rows = usage.execute(
            "SELECT COALESCE(provider,'unknown') AS provider, "
            "AVG(CASE WHEN ts >= ? THEN ttft_ms END) AS recent_ttft, "
            "COUNT(CASE WHEN ts >= ? THEN 1 END) AS recent_n, "
            "AVG(CASE WHEN ts < ? AND ts >= ? THEN ttft_ms END) AS base_ttft "
            "FROM usage_events WHERE ts >= ? AND ttft_ms IS NOT NULL GROUP BY provider",
            (since_hour, since_hour, since_hour, since_baseline, since_baseline),
        ).fetchall()
        for row in ttft_rows:
            recent = row["recent_ttft"]
            base = row["base_ttft"]
            if recent is None or base is None or float(base) <= 0 or int(row["recent_n"] or 0) < 3:
                continue
            increase = (float(recent) - float(base)) * 100.0 / float(base)
            if increase >= pct:
                provider = str(row["provider"])
                emit(
                    "upstream_failure",
                    "warning",
                    f"上游 {provider} 首字节时间恶化 {increase:.0f}%",
                    {"metric": "ttft_degradation", "provider": provider, "recent_ms": round(float(recent), 1), "baseline_ms": round(float(base), 1), "percent": round(increase, 2)},
                    f"upstream:ttft:{provider}:{now.strftime('%Y-%m-%dT%H')}",
                )
    except sqlite3.Error:
        pass
    finally:
        usage.close()


def _evaluate_credential_expiry(main: Any, config: dict[str, Any], emit: Any, now: datetime) -> None:
    keys = _ro(main.KEYS_DB)
    if keys is not None:
        try:
            cols = {row[1] for row in keys.execute("PRAGMA table_info(virtual_keys)").fetchall()}
            if "expires_at" in cols:
                days = float(config.get("key_expiry_days") or 7)
                limit = now + timedelta(days=days)
                for row in keys.execute(
                    "SELECT id, expires_at, key_prefix FROM virtual_keys WHERE enabled=1 AND expires_at IS NOT NULL"
                ).fetchall():
                    expires = _parse_iso(row["expires_at"])
                    if expires is None or expires < now or expires > limit:
                        continue
                    days_left = (expires - now).total_seconds() / 86400.0
                    emit(
                        "credential_expiry",
                        "warning",
                        f"密钥将在 {days_left:.1f} 天后到期：{row['key_prefix'] or row['id']}",
                        {"credential": "virtual_key", "id": row["id"], "key_prefix": row["key_prefix"], "expires_at": row["expires_at"]},
                        f"cred:{row['id']}:{expires.strftime('%Y-%m-%d')}",
                    )
        except sqlite3.Error:
            pass
        finally:
            keys.close()
    registry = _ro(main.REGISTRY_DB)
    if registry is not None:
        try:
            providers = [
                str(row["id"])
                for row in registry.execute("SELECT id FROM providers WHERE enabled=1 ORDER BY id").fetchall()
            ]
            latest: dict[str, datetime] = {}
            tables = {row[0] for row in registry.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "admin_changes" in tables:
                for row in registry.execute(
                    "SELECT ts, ops_json FROM admin_changes WHERE ops_json LIKE '%provider.set_secret%' ORDER BY ts ASC"
                ).fetchall():
                    ts = _parse_iso(row["ts"])
                    if ts is None:
                        continue
                    try:
                        ops = json.loads(row["ops_json"])
                    except ValueError:
                        continue
                    if not isinstance(ops, list):
                        continue
                    for op in ops:
                        if isinstance(op, dict) and op.get("op") == "provider.set_secret":
                            pid = str(op.get("id") or "")
                            if pid:
                                latest[pid] = ts
            days = float(config.get("upstream_rotation_days") or 90)
            cutoff = now - timedelta(days=days)
            for pid in providers:
                rotated = latest.get(pid)
                if rotated is not None and rotated >= cutoff:
                    continue
                reason = "never_rotated" if rotated is None else f"last_rotated={rotated.strftime('%Y-%m-%d')}"
                emit(
                    "credential_expiry",
                    "warning",
                    f"上游凭证需要轮换：{pid}",
                    {"credential": "upstream_provider", "provider_id": pid, "reason": reason, "rotation_days": days},
                    f"cred:provider:{pid}:{now.strftime('%Y-W%W')}",
                )
        except sqlite3.Error:
            pass
        finally:
            registry.close()


# ─── 安全通知（M14.21）────────────────────────────────────────────────────────


async def notify_security_event(admin_db: str, title: str, detail: dict[str, Any], *, account_login: str | None = None) -> None:
    """改密成功 / 管理员重置密码后的安全提醒：失败只记录，不回滚也不抛出。"""
    if not admin_db or not Path(admin_db).exists():
        return
    try:
        conn = _admin_conn(admin_db, write=True)
        if conn is None:
            return
        try:
            _ensure_default_rules(conn)
            rows = conn.execute(
                "SELECT * FROM alert_rules WHERE kind='security' AND enabled=1"
            ).fetchall()
            if not rows:
                return
            rules = [_rule_public(row) for row in rows]
            channels = {item["id"]: item for item in _load_channels(conn, redact_headers=False)}
            now = _now()
            account_emails: list[str] = []
            if account_login:
                if EMAIL_RE.match(account_login):
                    account_emails.append(account_login)
                try:
                    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(admin_accounts)").fetchall()}
                    if "email" in cols and "login_name" in cols:
                        email_row = conn.execute(
                            "SELECT email FROM admin_accounts WHERE login_name=? LIMIT 1", (account_login,)
                        ).fetchone()
                        email = str(email_row["email"] or "") if email_row is not None else ""
                        if EMAIL_RE.match(email) and email not in account_emails:
                            account_emails.append(email)
                except sqlite3.Error:
                    pass
            silenced = _active_silence(conn, "security", now)
            for rule in rules:
                detail_with = dict(detail)
                recipients = _event_recipients(conn, rule, [])
                for email in account_emails:
                    if email not in recipients:
                        recipients.append(email)
                if recipients:
                    detail_with["recipients"] = recipients
                if silenced is not None:
                    detail_with["silenced"] = True
                    detail_with["silence_reason"] = silenced["reason"]
                event = _create_event(
                    conn,
                    rule_id=rule["id"],
                    kind="security",
                    severity="info",
                    title=title,
                    detail=detail_with,
                    dedupe_key=None,
                    now=now,
                )
                if event is None:
                    continue
                target_channels = [channels[cid] for cid in rule.get("channel_ids") or [] if cid in channels and channels[cid]["enabled"]]
                if not rule.get("channel_ids"):
                    target_channels = [item for item in channels.values() if item["enabled"]]
                if target_channels and silenced is None:
                    await asyncio.to_thread(_dispatch_event, admin_db, event["id"], rule, target_channels, event)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        try:
            import logging

            logging.getLogger("aigateway.admin").warning("security notification failed")
        except Exception:  # noqa: BLE001
            pass


# ─── 路由 ─────────────────────────────────────────────────────────────────────


@router.get("/api/alerts")
async def alerts_overview(request: Request, limit: int = 100) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not isinstance(limit, int) or limit <= 0 or limit > 500:
        return JSONResponse({"error": "invalid_parameters", "detail": "limit 必须在 1–500"}, status_code=422)
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    try:
        _ensure_default_rules(conn)
        rules = _load_rules(conn)
        channels = _load_channels(conn)
        silences = _load_silences(conn)
        events = _load_events(conn, limit)
        deliveries = [
            {
                "id": int(row["id"]),
                "ts": row["ts"],
                "event_id": row["event_id"],
                "channel_id": row["channel_id"],
                "channel_kind": row["channel_kind"],
                "target": row["target"],
                "ok": bool(row["ok"]),
                "attempts": int(row["attempts"]),
                "error": row["error"],
            }
            for row in conn.execute(
                "SELECT * FROM alert_deliveries ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    return JSONResponse(
        {
            "sampled_at": _iso(),
            "rules": rules,
            "channels": channels,
            "silences": silences,
            "events": events,
            "deliveries": deliveries,
            "rule_kinds": list(RULE_KINDS),
            "channel_kinds": list(CHANNEL_KINDS),
        }
    )


def _channel_form_values(body: dict) -> dict:
    config = body.get("config") if isinstance(body.get("config"), dict) else {}
    return {
        "id": body.get("id"),
        "kind": body.get("kind"),
        "name": body.get("name"),
        "enabled": body.get("enabled", True),
        "url_ref": config.get("url_ref"),
        "host": config.get("host"),
        "port": config.get("port"),
        "username": config.get("username"),
        "password_ref": config.get("password_ref"),
        "from": config.get("from"),
        "to": config.get("to"),
        "tls": config.get("tls"),
    }


def _rule_form_values(body: dict) -> dict:
    return {
        "id": body.get("id"),
        "kind": body.get("kind"),
        "name": body.get("name"),
        "enabled": body.get("enabled", True),
        "channel_ids": body.get("channel_ids"),
        "recipients": body.get("recipients"),
        "subscriber_roles": body.get("subscriber_roles"),
        "config_json": body.get("config", {}),
    }


@router.post("/api/alerts/channels")
async def upsert_channel(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    body = await main._json_body(request)
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("alert_channel_upsert", _channel_form_values(body))
    if invalid is not None:
        return invalid
    problem = validate_channel_payload(body)
    if problem:
        return JSONResponse({"error": "invalid_parameters", "detail": problem}, status_code=422)
    confirm_entry, denied = confirm_layer.confirm_gate(request, "alert_channel_upsert", str(body["id"]), body)
    if denied is not None:
        return denied
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    now = _iso()
    try:
        existing = conn.execute("SELECT * FROM notification_channels WHERE id=?", (body["id"],)).fetchone()
        conn.execute(
            "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, name=excluded.name, "
            "config_json=excluded.config_json, enabled=excluded.enabled, updated_at=excluded.updated_at",
            (
                body["id"],
                body["kind"],
                body["name"].strip(),
                json.dumps(body.get("config") or {}, ensure_ascii=False, sort_keys=True),
                1 if body.get("enabled", True) is not False else 0,
                main._actor_id(ctx),
                existing["created_at"] if existing else now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM notification_channels WHERE id=?", (body["id"],)).fetchone()
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=str(body["id"]))
    return JSONResponse({"channel": _channel_public(row)})


@router.post("/api/alerts/rules")
async def upsert_rule(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    body = await main._json_body(request)
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("alert_rule_upsert", _rule_form_values(body))
    if invalid is not None:
        return invalid
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    now = _iso()
    confirm_entry = None
    try:
        channel_ids = {str(row["id"]) for row in conn.execute("SELECT id FROM notification_channels").fetchall()}
        problem = validate_rule_payload(body, channel_ids)
        if problem:
            return JSONResponse({"error": "invalid_parameters", "detail": problem}, status_code=422)
        confirm_entry, denied = confirm_layer.confirm_gate(request, "alert_rule_upsert", str(body["id"]), body)
        if denied is not None:
            return denied
        _ensure_rule_kind_schema(conn)
        existing = conn.execute("SELECT * FROM alert_rules WHERE id=?", (body["id"],)).fetchone()
        conn.execute(
            "INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, recipients_json, "
            "subscriber_roles_json, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, name=excluded.name, enabled=excluded.enabled, "
            "config_json=excluded.config_json, channel_ids_json=excluded.channel_ids_json, "
            "recipients_json=excluded.recipients_json, subscriber_roles_json=excluded.subscriber_roles_json, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (
                body["id"],
                body["kind"],
                body["name"].strip(),
                1 if body.get("enabled", True) is not False else 0,
                json.dumps(body.get("config") or {}, ensure_ascii=False, sort_keys=True),
                json.dumps(list(body.get("channel_ids") or []), ensure_ascii=False),
                json.dumps(list(body.get("recipients") or []), ensure_ascii=False),
                json.dumps(list(body.get("subscriber_roles") or []), ensure_ascii=False),
                main._actor_id(ctx),
                now,
            ),
        )
        row = conn.execute("SELECT * FROM alert_rules WHERE id=?", (body["id"],)).fetchone()
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=str(body["id"]))
    return JSONResponse({"rule": _rule_public(row)})


@router.post("/api/alerts/silences")
async def add_silence(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    body = await main._json_body(request)
    from server.chat.form_gate import form_validation_error

    starts = _parse_iso(body.get("starts_at"))
    ends = _parse_iso(body.get("ends_at"))
    hours_value = body.get("hours")
    if hours_value in (None, "") and starts is not None and ends is not None and ends > starts:
        hours_value = (ends - starts).total_seconds() / 3600
    if hours_value in (None, ""):
        hours_value = "1"
    invalid = form_validation_error(
        "alert_silence_add",
        {
            "reason": body.get("reason"),
            "hours": hours_value,
            "kinds": body.get("kinds", []),
        },
    )
    if invalid is not None:
        return invalid
    reason = body.get("reason")
    kinds = body.get("kinds", [])
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        return JSONResponse({"error": "invalid_parameters", "detail": "静默理由必填（最长 500 字）"}, status_code=422)
    if starts is None or ends is None or ends <= starts:
        return JSONResponse({"error": "invalid_parameters", "detail": "starts_at / ends_at 必须是带时区的 ISO 时间且结束晚于开始"}, status_code=422)
    if not isinstance(kinds, list) or any(item not in RULE_KINDS for item in kinds):
        return JSONResponse({"error": "invalid_parameters", "detail": "kinds 包含未知告警类型"}, status_code=422)
    confirm_entry, denied = confirm_layer.confirm_gate(request, "alert_silence_add", "silence", body)
    if denied is not None:
        return denied
    sid = "sil_" + uuid.uuid4().hex[:12]
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    try:
        conn.execute(
            "INSERT INTO alert_silences (id, reason, starts_at, ends_at, kinds_json, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (sid, reason.strip(), _iso(starts), _iso(ends), json.dumps(kinds), main._actor_id(ctx), _iso()),
        )
        row = conn.execute("SELECT * FROM alert_silences WHERE id=?", (sid,)).fetchone()
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=sid)
    return JSONResponse(
        {
            "silence": {
                "id": row["id"],
                "reason": row["reason"],
                "starts_at": row["starts_at"],
                "ends_at": row["ends_at"],
                "kinds": _json_col(row["kinds_json"], []),
                "created_by": row["created_by"],
                "created_at": row["created_at"],
            }
        }
    )


@router.post("/api/alerts/silences/{silence_id}/end")
async def end_silence(silence_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("alert_silence_end", {"silence_id": silence_id})
    if invalid is not None:
        return invalid
    confirm_entry, denied = confirm_layer.confirm_gate(request, "alert_silence_end", silence_id, {})
    if denied is not None:
        return denied
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    try:
        row = conn.execute("SELECT * FROM alert_silences WHERE id=?", (silence_id,)).fetchone()
        if row is None:
            return JSONResponse({"error": "silence_not_found"}, status_code=404)
        conn.execute(
            "UPDATE alert_silences SET ends_at=? WHERE id=?", (_iso(), silence_id)
        )
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=silence_id)
    return JSONResponse({"ok": True, "id": silence_id})


@router.post("/api/alerts/evaluate")
async def evaluate_alerts(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("alert_evaluate", {})
    if invalid is not None:
        return invalid
    confirm_entry, denied = confirm_layer.confirm_gate(request, "alert_evaluate", "alerts", {})
    if denied is not None:
        return denied
    result = await asyncio.to_thread(evaluate_all, main)
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref="alerts")
    return JSONResponse({"sampled_at": _iso(), **result})


@router.post("/api/alerts/events/{event_id}/ack")
async def ack_event(event_id: int, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("alert_event_ack", {"event_id": str(event_id)})
    if invalid is not None:
        return invalid
    confirm_entry, denied = confirm_layer.confirm_gate(request, "alert_event_ack", str(event_id), {})
    if denied is not None:
        return denied
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    try:
        row = conn.execute("SELECT * FROM alert_events WHERE id=?", (event_id,)).fetchone()
        if row is None:
            return JSONResponse({"error": "alert_event_not_found"}, status_code=404)
        conn.execute(
            "UPDATE alert_events SET status='acknowledged', acknowledged_by=?, acknowledged_at=? WHERE id=?",
            (main._actor_id(ctx), _iso(), event_id),
        )
        row = conn.execute("SELECT * FROM alert_events WHERE id=?", (event_id,)).fetchone()
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=str(event_id))
    return JSONResponse({"event": _event_public(row)})
