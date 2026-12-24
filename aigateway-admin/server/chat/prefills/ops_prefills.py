"""运维类写表单预填：告警通知 / 规则 / 静默 / 事件、订阅生命周期、成本分摊与模型同步。"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from server.chat.prefills.common import _admin, _ro
from server.chat.prefills.subscription_prefills import _current_period, _valid_date

_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
HOURS_DEFAULT = "1"


def _admin_path() -> tuple[str | None, str | None]:
    main = _admin()
    path = main.ADMIN_DB or ""
    if not path or not Path(path).exists():
        return None, "管理库未配置或文件不存在"
    return path, None


def _read_one(sql: str, params: tuple = ()) -> tuple[dict | None, str | None]:
    path, err = _admin_path()
    if err:
        return None, err
    try:
        conn = _ro(path)
        try:
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "管理库读不了（%s）" % type(exc).__name__
    return (dict(row) if row else None), None


def _table_exists(table: str) -> tuple[bool, str | None]:
    path, err = _admin_path()
    if err:
        return False, err
    try:
        conn = _ro(path)
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, "管理库读不了（%s）" % type(exc).__name__
    return (row is not None), None


def _json_text(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return "{}"


def _csv(values) -> str:
    if isinstance(values, str):
        return values
    if isinstance(values, (list, tuple)):
        return ", ".join(str(item) for item in values if str(item).strip())
    return ""


def prefill_alert_channel_upsert(args: dict) -> tuple[dict | None, str | None]:
    channel_id = str(args.get("id") or args.get("channel_id") or "").strip()
    kind = str(args.get("kind") or "webhook").strip() or "webhook"
    base = {
        "id": channel_id,
        "kind": kind,
        "name": str(args.get("name") or "").strip(),
        "enabled": True,
        "url_ref": "",
        "host": "",
        "port": "465",
        "username": "",
        "password_ref": "",
        "from": "",
        "to": "",
        "tls": "ssl",
    }
    if not channel_id:
        return base, None
    exists, err = _table_exists("notification_channels")
    if err:
        return None, err
    if not exists:
        return None, "管理库还没有通知渠道表（notification_channels），先打开告警与通知页初始化"
    row, err = _read_one("SELECT * FROM notification_channels WHERE id=?", (channel_id,))
    if err:
        return None, err
    if row is None:
        return base, None
    try:
        config = json.loads(row.get("config_json") or "{}")
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    base.update({
        "kind": str(row.get("kind") or kind),
        "name": str(row.get("name") or ""),
        "enabled": bool(row.get("enabled")),
        "url_ref": str(config.get("url_ref") or ""),
        "host": str(config.get("host") or ""),
        "port": str(config.get("port") if config.get("port") is not None else "465"),
        "username": str(config.get("username") or ""),
        "password_ref": str(config.get("password_ref") or ""),
        "from": str(config.get("from") or ""),
        "to": _csv(config.get("to")),
        "tls": str(config.get("tls") or "ssl"),
    })
    return base, None


def prefill_alert_rule_upsert(args: dict) -> tuple[dict | None, str | None]:
    rule_id = str(args.get("id") or args.get("rule_id") or "").strip()
    kind = str(args.get("kind") or "quota_threshold").strip() or "quota_threshold"
    base = {
        "id": rule_id,
        "kind": kind,
        "name": str(args.get("name") or "").strip(),
        "enabled": True,
        "channel_ids": "",
        "recipients": "",
        "subscriber_roles": "",
        "config_json": "{}",
    }
    if not rule_id:
        return base, None
    exists, err = _table_exists("alert_rules")
    if err:
        return None, err
    if not exists:
        return None, "管理库还没有告警规则表（alert_rules），先打开告警与通知页初始化"
    row, err = _read_one("SELECT * FROM alert_rules WHERE id=?", (rule_id,))
    if err:
        return None, err
    if row is None:
        return base, None
    try:
        config = json.loads(row.get("config_json") or "{}")
    except (TypeError, ValueError):
        config = {}
    try:
        channel_ids = json.loads(row.get("channel_ids_json") or "[]")
    except (TypeError, ValueError):
        channel_ids = []
    try:
        recipients = json.loads(row.get("recipients_json") or "[]")
    except (TypeError, ValueError):
        recipients = []
    try:
        roles = json.loads(row.get("subscriber_roles_json") or "[]")
    except (TypeError, ValueError):
        roles = []
    base.update({
        "kind": str(row.get("kind") or kind),
        "name": str(row.get("name") or ""),
        "enabled": bool(row.get("enabled")),
        "channel_ids": _csv(channel_ids),
        "recipients": _csv(recipients),
        "subscriber_roles": _csv(roles),
        "config_json": _json_text(config if isinstance(config, dict) else {}),
    })
    return base, None


def _split_csv(raw) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [item.strip() for item in str(raw or "").replace("，", ",").split(",") if item.strip()]


def prefill_alert_silence_add(args: dict) -> tuple[dict | None, str | None]:
    if args.get("reason") is not None and len(str(args.get("reason"))) > 500:
        return None, "静默理由最长 500 字"
    hours = args.get("hours")
    if hours in (None, ""):
        hours = HOURS_DEFAULT
    return {
        "reason": str(args.get("reason") or "").strip(),
        "hours": str(hours),
        "kinds": _csv(args.get("kinds")) if not isinstance(args.get("kinds"), str) else args.get("kinds"),
    }, None


def prefill_alert_silence_end(args: dict) -> tuple[dict | None, str | None]:
    silence_id = str(args.get("silence_id") or args.get("id") or "").strip()
    if not silence_id:
        return None, "要给静默窗口编号"
    if not _ID_RE.fullmatch(silence_id):
        return None, "静默窗口编号非法（小写字母、数字、-、_，1–64）"
    exists, err = _table_exists("alert_silences")
    if err:
        return None, err
    if not exists:
        return None, "管理库还没有静默窗口表（alert_silences），先打开告警与通知页初始化"
    row, err = _read_one("SELECT * FROM alert_silences WHERE id=?", (silence_id,))
    if err:
        return None, err
    if row is None:
        return None, "没有这个静默窗口：" + silence_id
    return {
        "silence_id": silence_id,
        "reason_text": str(row.get("reason") or ""),
        "ends_at": str(row.get("ends_at") or ""),
    }, None


def prefill_alert_event_ack(args: dict) -> tuple[dict | None, str | None]:
    raw = args.get("event_id") if args.get("event_id") is not None else args.get("id")
    text = str(raw or "").strip()
    if not text:
        return None, "要给告警事件编号"
    if not re.fullmatch(r"[1-9][0-9]{0,11}", text):
        return None, "告警事件编号必须是正整数"
    exists, err = _table_exists("alert_events")
    if err:
        return None, err
    if not exists:
        return None, "管理库还没有告警事件表（alert_events），先打开告警与通知页初始化"
    row, err = _read_one("SELECT * FROM alert_events WHERE id=?", (int(text),))
    if err:
        return None, err
    if row is None:
        return None, "没有这条告警事件：" + text
    return {
        "event_id": text,
        "title_text": str(row.get("title") or ""),
        "kind_text": str(row.get("kind") or ""),
        "status_text": "未确认" if str(row.get("status") or "") == "open" else "已确认",
    }, None


def prefill_alert_evaluate(args: dict) -> tuple[dict | None, str | None]:
    return {"scope": "按当前告警规则计算并生成去重后的告警事件，可能触发通知投递；不改规则与静默配置"}, None


def prefill_subscription_lifecycle_run(args: dict) -> tuple[dict | None, str | None]:
    return {
        "scope": "检查全部订阅：符合条件时顺延周期，上游明确无套餐时标记失效，连续 401/403 后停用绑定接入方与线路并重载网关；需要二次验证",
    }, None


def prefill_cost_allocation_run(args: dict) -> tuple[dict | None, str | None]:
    period = str(args.get("period") or "").strip() or _current_period()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        return None, "账期格式应为 YYYY-MM（例如 2026-12）"
    return {
        "period": period,
        "scope": "仅重算账期 " + period + " 的分摊草稿；不覆盖已确认账单，不改变订阅持有实例",
    }, None


def prefill_model_sync(args: dict) -> tuple[dict | None, str | None]:
    provider_id = str(args.get("provider_id") or args.get("id") or "").strip()
    if not provider_id:
        return None, "要给接入方编号"
    if not _ID_RE.fullmatch(provider_id):
        return None, "接入方编号非法（小写字母、数字、-、_，1–64）"
    main = _admin()
    path = main.REGISTRY_DB or ""
    if not path or not Path(path).exists():
        return None, "管理面没有接登记库"
    try:
        conn = _ro(path)
        try:
            row = conn.execute("SELECT id, name FROM providers WHERE id=?", (provider_id,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "登记库读不了（%s）" % type(exc).__name__
    if row is None:
        return None, "没有这个接入方：" + provider_id
    return {
        "provider_id": provider_id,
        "provider_name": str(row["name"] or ""),
        "scope": "检测 " + (str(row["name"] or "") or provider_id) + " 的上游模型清单；只生成待确认的新增线路，不自动停用或删除本地模型",
    }, None
