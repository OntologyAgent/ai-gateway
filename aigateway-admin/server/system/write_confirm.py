"""写操作统一确认层（#235）：只读三项投影、一次性确认令牌门禁与统一确认审计。

- `POST /api/confirm/preview` 由服务端单点生成「改了什么 / 影响哪些模型组 / 是否需要重载」，
  任一项缺失时不签发令牌；预览只读，不写库、不写审计、不调网关。
- 19 类独立写操作在会话、权限与既有二次验证之后、执行之前调用 `confirm_gate`：
  校验并消费请求头 `X-Confirm-Token`（绑定账号、会话、kind、target 与非敏感参数摘要）。
- 确认执行成功后写 `admin_auth_events` 的 `write_confirmed` 事件，并供 `/api/changes` 只读投影。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.auth.permissions import (
    WRITE_KIND_ACTIONS,
    WRITE_KIND_EXTRA_ACTIONS,
    evaluate,
)

logger = logging.getLogger("agw.confirm")

CONFIRM_TOKEN_TTL_SECONDS = 600
_confirm_tokens: dict[str, dict] = {}
router = APIRouter()

_SENSITIVE_KEYS = frozenset({
    "password", "admin_password", "new_password", "current_password", "confirm_password",
    "secret", "token", "reauth_token", "confirm_token", "authorization", "plaintext",
    "api_key", "apikey", "private_key", "key_hash",
})

_IDENTITY_PREFIXES = ("key.", "org.", "user.", "team.", "project.", "agent.")
_PROPOSAL_KINDS = frozenset({"tracking_proposal_ignore", "tracking_proposal_reject"})
_PROPOSAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _main():
    from server import main

    return main


# ── 参数摘要与令牌 ──────────────────────────────────────────


def _is_sensitive_key(key: str) -> bool:
    lower = key.lower()
    if lower in _SENSITIVE_KEYS:
        return True
    if lower.endswith("password") or lower.endswith("_password"):
        return True
    if lower.endswith("secret") or lower.endswith("_secret"):
        return True
    if lower.endswith("_token"):
        return True
    return False


def _canonical(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(key): _canonical(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if not _is_sensitive_key(str(key))
        }
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    return value


def params_digest(params: object) -> str:
    """非敏感规范化参数摘要：口令、密钥、令牌等字段不参与。"""
    normalized = _canonical(params if isinstance(params, dict) else {})
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _prune_tokens(now: float) -> None:
    for token in [key for key, entry in _confirm_tokens.items() if entry.get("expires_at", 0) < now]:
        _confirm_tokens.pop(token, None)


def _confirm_error(code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=403)


def confirm_gate(
    request: Request, kind: str, target: str, params: dict | None = None,
) -> tuple[dict | None, JSONResponse | None]:
    """校验并消费一次性确认令牌；失败返回 403 与统一错误码，不进入执行。"""
    token = (request.headers.get("x-confirm-token") or "").strip()
    if not token:
        return None, _confirm_error("confirm_required", "写操作需要先预览并确认：缺少 X-Confirm-Token 请求头。")
    entry = _confirm_tokens.get(token)
    if entry is None:
        return None, _confirm_error("confirm_invalid", "确认令牌无效，请重新预览。")
    if entry.get("used"):
        return None, _confirm_error("confirm_consumed", "确认令牌已使用过，请重新预览。")
    if time.time() > entry.get("expires_at", 0):
        return None, _confirm_error("confirm_expired", "确认令牌已过期，请重新预览。")
    main = _main()
    ctx = main._session(request) or {}
    account_id = str(ctx.get("account_id") or "")
    session_id = str(ctx.get("session_id") or "")
    if (
        entry.get("kind") != kind
        or entry.get("target") != str(target or "")
        or entry.get("account_id") != account_id
        or entry.get("session_id") != session_id
        or entry.get("digest") != params_digest(params or {})
    ):
        return None, _confirm_error("confirm_scope_mismatch", "确认令牌与当前操作、账号或参数不匹配，请重新预览。")
    entry["used"] = True
    return entry, None


# ── 统一确认审计 ────────────────────────────────────────────


def _write_confirm_event(
    request: Request, ctx: dict, kind: str, target: str, confirm: dict,
    execution_ref: str | None, reload_ok: bool | None,
) -> None:
    main = _main()
    store = main._get_auth_store()
    if store is None:
        logger.warning("write_confirmed audit skipped: admin store unavailable")
        return
    detail = {
        "kind": kind,
        "target": target,
        "what": str(confirm.get("what") or ""),
        "model_groups": str(confirm.get("model_groups") or ""),
        "reload": str(confirm.get("reload") or ""),
        "execution_ref": str(execution_ref if execution_ref not in (None, "") else target),
        "reload_ok": reload_ok,
    }
    try:
        store.record_auth_event(
            "write_confirmed",
            actor_id=main._actor_id(ctx),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
            method=kind,
            result="success",
            detail=detail,
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不吞掉已完成的写结果
        logger.warning("write_confirmed audit failed: %s", type(exc).__name__)


def record_write_confirmed(
    request: Request, entry: dict | None, *, execution_ref: str | None = None,
    reload_ok: bool | None = None,
) -> None:
    """独立写操作确认执行成功后写一条统一确认审计。"""
    if not entry:
        return
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return
    _write_confirm_event(
        request, ctx, str(entry.get("kind") or ""), str(entry.get("target") or ""),
        entry.get("confirm") or {}, execution_ref, reload_ok,
    )


def record_plan_confirmed(
    request: Request, ctx: dict, confirm: dict, change_id: str, *, reload_ok: bool | None = None,
) -> None:
    """计划类操作由 /api/change/apply 在应用成功后写统一确认审计。"""
    _write_confirm_event(request, ctx, "change_plan", change_id, confirm or {}, change_id, reload_ok)


def _confirm_category(kind: str) -> str:
    if kind.startswith("account_"):
        return "permission"
    if kind == "reload":
        return "reload"
    if kind in ("cost_allocation_run", "subscription_lifecycle_run"):
        return "price"
    return "config"


def write_confirm_changes(db_path: str | Path | None, *, limit: int = 200) -> list[dict]:
    """把 write_confirmed 事件投影成与 /api/changes 同形状的只读行。"""
    if not db_path or not Path(db_path).exists():
        return []
    safe_limit = max(1, min(int(limit), 200))
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT e.id, e.ts, e.actor_id, e.source_ip, e.result, e.method, e.detail, "
                "a.login_name AS actor_login, a.display_name AS actor_display "
                "FROM admin_auth_events e LEFT JOIN admin_accounts a ON a.id = e.actor_id "
                "WHERE e.event = 'write_confirmed' ORDER BY e.id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out: list[dict] = []
    for row in rows:
        item = dict(row)
        detail: dict = {}
        raw = item.get("detail")
        if isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {}
            detail = parsed if isinstance(parsed, dict) else {}
        kind = str(detail.get("kind") or item.get("method") or "")
        target = str(detail.get("target") or "")
        what = str(detail.get("what") or "")
        actor = str(item.get("actor_login") or item.get("actor_display") or item.get("actor_id") or "系统")
        out.append({
            "change_id": "confirm-" + str(item.get("id")),
            "ts": item.get("ts") or "",
            "actor": actor,
            "source_ip": item.get("source_ip"),
            "reason": what or ("确认执行 " + kind),
            "result": "applied" if item.get("result") == "success" else "rejected",
            "ops": [{"op": kind, "id": target}],
            "category": _confirm_category(kind),
            "scope": None,
            "detail": what or kind,
            "changes": [],
            "source": "admin_auth_events",
            "event": "write_confirmed",
            "kind": kind,
            "target": target,
            "execution_ref": detail.get("execution_ref"),
            "reload_ok": detail.get("reload_ok"),
            "confirm": {
                "what": detail.get("what"),
                "model_groups": detail.get("model_groups"),
                "reload": detail.get("reload"),
            },
        })
    return out


# ── 只读三项投影 ────────────────────────────────────────────


def _assemble(what: str, model_groups: str, reload_line: str, missing: list[str] | None = None) -> dict:
    reasons = list(missing or [])
    if not what and not any(item.startswith("改了什么") for item in reasons):
        reasons.insert(0, "改了什么：无法读取目标或现状，暂不能确认")
    if not model_groups and not any(item.startswith("影响哪些模型组") for item in reasons):
        reasons.append("影响哪些模型组：无法判定，暂不能确认")
    if not reload_line and not any(item.startswith("是否需要重载") for item in reasons):
        reasons.append("是否需要重载：无法判定，暂不能确认")
    return {
        "what": what,
        "model_groups": model_groups,
        "reload": reload_line,
        "confirmable": bool(what and model_groups and reload_line),
        "missing": reasons,
    }


def _admin_rows(sql: str, args: tuple = ()) -> list[dict] | None:
    main = _main()
    db = main.ADMIN_DB
    if not db or not Path(db).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _account_row(account_id: str) -> tuple[dict | None, bool]:
    rows = _admin_rows(
        "SELECT id, login_name, display_name, status, kind FROM admin_accounts WHERE id = ?",
        (account_id,),
    )
    if rows is None:
        return None, False
    return (rows[0] if rows else None), True


def _account_label(target: str, row: dict) -> str:
    login = str(row.get("login_name") or target)
    display = str(row.get("display_name") or "").strip()
    if display:
        return f"{login}（{display}，ID：{target}）"
    return f"{login}（ID：{target}）"


def account_create_target(body: dict) -> str:
    raw = body.get("login_name") or body.get("user_id") or body.get("email") or "account"
    return str(raw).strip() or "account"


def tracking_target(provider_id: str | None, source_id: str | None) -> str:
    provider = str(provider_id or "").strip()
    source = str(source_id or "").strip()
    if provider and source:
        return f"{provider}/{source}"
    if provider:
        return provider
    if source:
        return source
    return "all"


def _build_account_confirm(kind: str, target: str, params: dict) -> dict:
    model = "不涉及（登录账号不改模型组）"
    reload_line = "不需要重载（不涉及网关快照）"
    if kind == "account_create":
        body = params or {}
        login_name = str(body.get("login_name") or target or "").strip()
        if not login_name:
            return _assemble("", model, reload_line, ["改了什么：缺少登录名"])
        account_kind = str(body.get("kind") or "internal")
        display = str(body.get("display_name") or "").strip()
        role = body.get("role")
        if account_kind == "external":
            what = f"创建外部登录账号 {login_name}"
        else:
            what = f"创建内部登录账号 {login_name}"
            if role:
                what += f"，初始角色 {role}"
        if display:
            what += f"（{display}）"
        return _assemble(what, model, reload_line)
    row, readable = _account_row(target)
    if not readable:
        return _assemble("", model, reload_line, ["改了什么：读取账号信息失败"])
    if row is None:
        return _assemble("", model, reload_line, [f"改了什么：找不到登录账号 {target}"])
    label = _account_label(target, row)
    if kind == "account_disable":
        what = f"停用登录账号 {label}"
    elif kind == "account_enable":
        what = f"启用登录账号 {label}"
    elif kind == "account_role":
        role = str((params or {}).get("role") or "").strip()
        what = f"修改登录账号 {label} 的角色" + (f"为 {role}" if role else "")
    elif kind == "account_invite":
        what = f"给登录账号 {label} 重发一次性邀请链接"
    else:  # account_reset_password
        what = f"重置登录账号 {label} 的密码并撤销全部会话"
    return _assemble(what, model, reload_line)


def _build_alert_confirm(kind: str, target: str, params: dict) -> dict:
    model = "不涉及（告警配置不影响选路）"
    reload_line = "不需要重载（不涉及网关快照）"
    body = params or {}
    if kind == "alert_channel_upsert":
        channel_id = str(target or body.get("id") or "").strip()
        if not channel_id:
            return _assemble("", model, reload_line, ["改了什么：缺少渠道编号"])
        rows = _admin_rows(
            "SELECT id, name, enabled FROM notification_channels WHERE id = ?", (channel_id,),
        )
        if rows is None:
            return _assemble("", model, reload_line, ["改了什么：读取通知渠道现状失败"])
        existing = rows[0] if rows else None
        name = str(body.get("name") or (existing or {}).get("name") or "").strip()
        what = ("更新" if existing else "新建") + f"告警通知渠道 {channel_id}"
        if name:
            what += f"（{name}）"
        if existing and "enabled" in body:
            before = bool(existing.get("enabled"))
            after = bool(body.get("enabled", True))
            if before != after:
                what += "：" + ("启用 → 停用" if before else "停用 → 启用")
        return _assemble(what, model, reload_line)
    if kind == "alert_rule_upsert":
        rule_id = str(target or body.get("id") or "").strip()
        if not rule_id:
            return _assemble("", model, reload_line, ["改了什么：缺少规则编号"])
        rows = _admin_rows("SELECT id, name, enabled FROM alert_rules WHERE id = ?", (rule_id,))
        if rows is None:
            return _assemble("", model, reload_line, ["改了什么：读取告警规则现状失败"])
        existing = rows[0] if rows else None
        name = str(body.get("name") or (existing or {}).get("name") or "").strip()
        what = ("更新" if existing else "新建") + f"告警规则 {rule_id}"
        if name:
            what += f"（{name}）"
        if existing and "enabled" in body:
            before = bool(existing.get("enabled"))
            after = bool(body.get("enabled", True))
            if before != after:
                what += "：" + ("启用 → 停用" if before else "停用 → 启用")
        return _assemble(what, model, reload_line)
    if kind == "alert_silence_add":
        reason = str(body.get("reason") or "").strip()
        hours = body.get("hours")
        what = "新建告警静默窗口"
        if reason:
            what += f"：{reason}"
        if isinstance(hours, (int, float)) or (isinstance(hours, str) and hours.strip()):
            what += f"，持续 {hours} 小时"
        return _assemble(what, model, reload_line)
    if kind == "alert_silence_end":
        silence_id = str(target or "").strip()
        if not silence_id:
            return _assemble("", model, reload_line, ["改了什么：缺少静默窗口编号"])
        rows = _admin_rows("SELECT reason FROM alert_silences WHERE id = ?", (silence_id,))
        reason = str(rows[0].get("reason") or "").strip() if rows else ""
        what = f"立即结束告警静默窗口 {silence_id}" + (f"（{reason}）" if reason else "")
        return _assemble(what, model, reload_line)
    if kind == "alert_event_ack":
        event_id = str(target or "").strip()
        if not event_id:
            return _assemble("", model, reload_line, ["改了什么：缺少告警事件编号"])
        rows = None
        if event_id.isdigit():
            rows = _admin_rows("SELECT title FROM alert_events WHERE id = ?", (int(event_id),))
        title = str(rows[0].get("title") or "").strip() if rows else ""
        what = f"确认告警事件 {event_id}" + (f"（{title}）" if title else "")
        return _assemble(what, model, reload_line)
    # alert_evaluate
    what = "立即评估全部告警规则并生成告警事件"
    return _assemble(what, model, reload_line)


def _model_names_for_disable_ops(ops: list[dict]) -> list[str] | None:
    main = _main()
    db = main.REGISTRY_DB
    if not db or not Path(db).exists():
        return None
    provider_ids = {str(op.get("id") or "") for op in ops if op.get("op") == "provider.disable"}
    endpoint_ids = {str(op.get("id") or "") for op in ops if op.get("op") == "endpoint.disable"}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT id, provider_id, model_name FROM endpoints").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    names: set[str] = set()
    for row in rows:
        endpoint_id = str(row["id"] or "")
        provider_id = str(row["provider_id"] or "")
        if endpoint_id in endpoint_ids or provider_id in provider_ids:
            model_name = str(row["model_name"] or "").strip()
            if model_name:
                names.add(model_name)
    return sorted(names)


def _build_lifecycle_confirm() -> dict:
    main = _main()
    service = main.subscription_service
    lifecycle = main.subscription_lifecycle_service
    try:
        holdings = service.list_subscriptions(main.ADMIN_DB, main.REGISTRY_DB)
    except Exception:  # noqa: BLE001
        return _assemble("执行一轮订阅生命周期检查", "", "", [
            "影响哪些模型组：读取订阅候选失败",
            "是否需要重载：读取订阅候选失败",
        ])
    snapshot = lifecycle._registry_snapshot(main.REGISTRY_DB)
    if snapshot is None:
        return _assemble("执行一轮订阅生命周期检查", "", "", [
            "影响哪些模型组：登记库快照读取失败",
            "是否需要重载：登记库快照读取失败",
        ])
    providers, endpoints = snapshot
    candidates: list[dict] = []
    disable_ops: list[dict] = []
    for holding in holdings:
        if str(holding.get("status") or "active") != "active":
            continue
        if str(holding.get("effective_state") or "") not in ("active", "expired"):
            continue
        raw_bindings = holding.get("bindings")
        bindings: list[dict] = [item for item in raw_bindings if isinstance(item, dict)] if isinstance(raw_bindings, list) else []
        provider_ids = lifecycle.bound_provider_ids(bindings, endpoints)
        if not provider_ids:
            fallback = str(holding.get("provider_id") or "")
            if fallback in providers:
                provider_ids = [fallback]
        if not provider_ids:
            continue
        candidates.append(holding)
        disable_ops.extend(lifecycle.disable_ops_for_holding(bindings, providers, endpoints))
    what = f"执行一轮订阅生命周期检查：检查 {len(candidates)} 个订阅"
    if disable_ops:
        names = _model_names_for_disable_ops(disable_ops)
        if names is None:
            return _assemble(what, "", "需要（执行时若有订阅失效停用线路会自动重载）", [
                "影响哪些模型组：读取登记库线路失败",
            ])
        if names:
            model_groups = "可能影响：" + "、".join(names) + "（仅在上游判定失效并停用线路时）"
            reload_line = "需要（执行时若有订阅失效停用线路会自动重载）"
            return _assemble(what, model_groups, reload_line)
    if candidates:
        return _assemble(
            what,
            "不涉及（本轮候选订阅没有可停用的启用线路）",
            "不需要重载（没有可停用的启用线路）",
        )
    return _assemble(
        what,
        "不涉及（本轮没有候选订阅）",
        "不需要重载（没有可停用的启用线路）",
    )


def build_confirm(kind: str, target: str, params: dict | None = None) -> dict:
    """按 kind 生成统一三项投影；只读，不产生任何写入或外部调用。"""
    params = params if isinstance(params, dict) else {}
    if kind.startswith("account_"):
        return _build_account_confirm(kind, target, params)
    if kind.startswith("alert_"):
        return _build_alert_confirm(kind, target, params)
    if kind == "backup":
        return _assemble(
            "立即备份四个数据库（登记库、密钥库、用量库、管理库）",
            "不涉及（仅生成数据库快照，不改模型组）",
            "不需要重载（不涉及网关快照）",
        )
    if kind == "reload":
        return _assemble(
            "让网关重载当前登记库快照",
            "不涉及（不改配置）",
            "需要（本次即执行重载）",
        )
    if kind == "tracking_run":
        provider_id = str(params.get("provider_id") or "").strip()
        source_id = str(params.get("source_id") or "").strip()
        if not provider_id and not source_id and target and target != "all":
            if "/" in target:
                provider_id, source_id = (target.split("/", 1) + [""])[:2]
            else:
                provider_id = target
        if provider_id and source_id:
            what = f"重试上游数据源 {provider_id}/{source_id}"
        elif provider_id:
            what = f"执行上游跟踪运行（接入方 {provider_id}）"
        elif source_id:
            what = f"执行上游跟踪运行（数据源 {source_id}）"
        else:
            what = "执行全量上游跟踪运行"
        return _assemble(
            what,
            "不涉及（只生成运行与提案，不改模型组）",
            "不需要重载（不涉及网关快照）",
        )
    if kind in ("tracking_proposal_ignore", "tracking_proposal_reject"):
        verb = "忽略" if kind.endswith("ignore") else "驳回"
        reason = str(params.get("reason") or "").strip()
        what = f"{verb}跟踪提案 {target}" + (f"，理由：{reason}" if reason else "")
        return _assemble(
            what,
            "不涉及（只处理跟踪提案，不改模型组）",
            "不需要重载（不涉及网关快照）",
        )
    if kind == "cost_allocation_run":
        period = str(params.get("period") or target or "").strip()
        if not period:
            return _assemble("", "不涉及（只重算成本分摊草稿，不改模型组）",
                             "不需要重载（不涉及网关快照）", ["改了什么：缺少账期"])
        return _assemble(
            f"重算账期 {period} 的分摊草稿",
            "不涉及（只重算成本分摊草稿，不改模型组）",
            "不需要重载（不涉及网关快照）",
        )
    if kind == "subscription_lifecycle_run":
        return _build_lifecycle_confirm()
    if kind == "model_sync":
        what = f"同步接入方 {target} 的模型清单（检测只读，写入转计划确认）"
        return _assemble(
            what,
            "不涉及（检测只读，写入经计划链路评估影响）",
            "不需要重载（检测阶段不改配置）",
        )
    return _assemble("", "", "")


# ── 计划链路三项投影（/api/change/plan）────────────────────

_MODEL_GROUP_NOTE = "模型组属性 / 发布可见性变更，不直接改变客户端模型路由"
_MODEL_GROUP_FIELDS = ("published", "visibility_mode", "visible_orgs")
_MODEL_GROUP_FIELD_LABELS = {
    "published": "对外发布",
    "visibility_mode": "可见性",
    "visible_orgs": "可见组织",
}
_MODEL_GROUP_VISIBILITY_LABELS = {
    "all": "所有组织可见",
    "selected": "仅选定组织可见",
}


def _model_group_value_text(field: str, value: object) -> str:
    """与前端 modelGroupChangeLines 的取值口径一致（已发布/未发布、可见性枚举、组织按「、」连）。"""
    if field == "published":
        if value is True:
            return "已发布"
        if value is False:
            return "未发布"
    if field == "visibility_mode" and isinstance(value, str) and value in _MODEL_GROUP_VISIBILITY_LABELS:
        return _MODEL_GROUP_VISIBILITY_LABELS[value]
    if field == "visible_orgs":
        if not isinstance(value, list) or not value:
            return "无"
        return "、".join(str(item) for item in value)
    if value is None or value == "":
        return "无"
    return str(value)


def _model_group_change_lines(changes: list) -> list[str]:
    """对外发布 / 可见性 / 可见组织的变化前后；仅属性变更不产生行，新建按「无 → 当前值」。"""
    lines: list[str] = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        before_value = change.get("before")
        after_value = change.get("after")
        before = before_value if isinstance(before_value, dict) else None
        after = after_value if isinstance(after_value, dict) else None
        created = before is None
        for field in _MODEL_GROUP_FIELDS:
            before_raw = None if created else before.get(field)
            after_raw = after.get(field) if after is not None else None
            if created:
                if field == "visible_orgs" and (not isinstance(after_raw, list) or not after_raw):
                    continue
            elif _model_group_value_text(field, before_raw) == _model_group_value_text(field, after_raw):
                continue
            lines.append(
                f"{_MODEL_GROUP_FIELD_LABELS[field]}："
                f"{_model_group_value_text(field, before_raw)} → {_model_group_value_text(field, after_raw)}"
            )
    return lines


def _identity_models_list(value: object) -> list[str]:
    """身份库 models 列（JSON 数组文本 / 数组 / NULL）解析成名单；NULL / 坏值按不限（空名单）。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item)]
    if isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return []
        try:
            parsed = json.loads(trimmed)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item) for item in parsed if str(item)]
        return [item.strip() for item in trimmed.split(",") if item.strip()]
    return []


def _identity_layer_models(conn: sqlite3.Connection, table: str, row_id: str | None) -> list[str]:
    if not row_id:
        return []
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if "models" not in columns:
        return []
    row = conn.execute(f"SELECT models FROM {table} WHERE id = ?", (row_id,)).fetchone()
    if row is None:
        return []
    return _identity_models_list(row[0])


def _identity_team_org(conn: sqlite3.Connection, team_id: str | None) -> str | None:
    """团队所属组织：key.create 未显式给 organization_id 时按团队推导（与网关 effective_org 同口径）。"""
    if not team_id:
        return None
    columns = {row[1] for row in conn.execute("PRAGMA table_info(teams)").fetchall()}
    if "organization_id" not in columns:
        return None
    row = conn.execute("SELECT organization_id FROM teams WHERE id = ?", (team_id,)).fetchone()
    if row is None or not row[0]:
        return None
    return str(row[0])


def _key_create_final_models(changes: list) -> str | None:
    """key.create 的最终可用模型：密钥、项目、团队、组织四层名单取交集。

    该层为空或含 `*` 视为不限，不参与交集；四层都不限 => 「不限制」；
    交集为空 => 明确提示没有可用模型。读身份库失败返回 None（退回原文案）。
    """
    main = _main()
    keys_db = getattr(main, "KEYS_DB", None)
    if not keys_db or not Path(keys_db).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{keys_db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    parts: list[str] = []
    try:
        for change in changes:
            if not isinstance(change, dict) or str(change.get("op") or "") != "key.create":
                continue
            after = change.get("after")
            row = after if isinstance(after, dict) else {}
            team_id = row.get("team_id")
            org_id = row.get("organization_id") or _identity_team_org(conn, team_id)
            layers = [
                _identity_models_list(row.get("allowed_models")),
                _identity_layer_models(
                    conn,
                    "projects",
                    row.get("owner_project_id") or row.get("default_project_id"),
                ),
                _identity_layer_models(conn, "teams", team_id),
                _identity_layer_models(conn, "organizations", org_id),
            ]
            constrained = [layer for layer in layers if layer and "*" not in layer]
            if not constrained:
                parts.append("不限制")
                continue
            models = [model for model in constrained[0] if all(model in layer for layer in constrained[1:])]
            if not models:
                parts.append("各层上限没有交集，没有任何可用模型")
                continue
            parts.append("、".join(models))
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not parts:
        return None
    return "；".join(parts)


def _describe_plan_model_groups(changes: list, impact: dict) -> str:
    ops = [str(change.get("op") or "") for change in changes if isinstance(change, dict)]
    if ops and all(op == "key.create" for op in ops):
        final_models = _key_create_final_models(changes)
        if final_models is not None:
            return final_models
    identity = bool(ops) and all(
        any(op.startswith(prefix) for prefix in _IDENTITY_PREFIXES) for op in ops
    )
    if identity or impact.get("key_ops") is not None or impact.get("subjects") is not None:
        return "不涉及（这份变更动的是身份库：组织 / 用户 / 团队 / 项目 / Agent / 密钥）"
    def all_prefix(*prefixes: str) -> bool:
        return bool(ops) and all(op.startswith(prefixes) for op in ops)
    if all_prefix("model_group."):
        lines = _model_group_change_lines(changes)
        return _MODEL_GROUP_NOTE + ("（" + "；".join(lines) + "）" if lines else "")
    if all_prefix("setting."):
        return "不涉及（这份变更改的是统计设置）"
    if all_prefix("dictionary."):
        return "不涉及（这份变更维护的是归属字典）"
    if all_prefix("price_rule."):
        return "不涉及（这份变更维护的是规则集）"
    if all_prefix("price."):
        return "不涉及（这份变更维护的是价格表）"
    if all_prefix("provider_fee."):
        return "不涉及（这份变更维护的是平台费与 BYOK 费）"
    if all_prefix("credit_pack."):
        return "不涉及（这份变更维护的是积分包目录）"
    if all_prefix("credit_ledger."):
        return "不涉及（这份变更改的是积分账本）"
    if all_prefix("billing_plan."):
        return "不涉及（这份变更维护的是订阅套餐目录）"
    if all_prefix("billing_plan_holding."):
        return "不涉及（这份变更登记的是套餐持有实例）"
    if ops and all(
        op.startswith("model_alias.") or op.startswith("endpoint_price_binding.") for op in ops
    ):
        return "不涉及（这份变更维护的是模型别名或接入点绑价）"
    pricing_prefixes = (
        "price.", "price_rule.", "provider_fee.", "credit_pack.", "credit_ledger.",
        "billing_plan.", "billing_plan_holding.",
    )
    if ops and all(op.startswith(pricing_prefixes) for op in ops):
        return "不涉及（这份变更维护的是价格表或规则集）"
    groups = impact.get("model_groups") or []
    if groups:
        return "、".join(str(item) for item in groups)
    return "没有匹配的模型组（这份变更还不涉及客户端模型）"


# #200 AC-3：身份数据不可读时面向用户的拒绝原因（不暴露 keys_store_* 内部标识与底层英文 stderr）。
_IDENTITY_IMPACT_CAUSES = {
    "keys_store_not_configured": "管理面没有配置身份库",
    "keys_store_unreadable": "身份库文件打不开或读不了",
}


def identity_unreadable_reason(cause: str) -> str:
    return (
        f"无法读取组织、成员、密钥等身份数据（{cause}），影响面算不出来，不能确认停用。"
        "请检查管理面的身份库文件路径与结构（GATEWAY_KEYS_SQLITE_PATH）。"
    )


def _identity_failure_cause(detail: object, report: object) -> str | None:
    errors = report.get("errors") if isinstance(report, dict) else None
    joined = "；".join(str(item) for item in errors) if isinstance(errors, list) else ""
    haystack = (str(detail or "") + "\n" + joined).lower()
    if "cannot open keys store" in haystack:
        return "身份库文件打不开或读不了"
    if "身份库结构与本二进制不匹配" in haystack:
        return "身份库结构与网关不匹配"
    if "必须用 --keys 指定身份库文件" in haystack:
        return "管理面没有配置身份库"
    return None


def identity_failure_reason(detail: object, report: object) -> str | None:
    """身份库打不开/读不了/结构不匹配的拒绝统一映射为可读中文原因；其他失败返回 None。"""
    cause = _identity_failure_cause(detail, report)
    return identity_unreadable_reason(cause) if cause else None


def build_plan_confirm(report: dict, impact: object) -> dict:
    """计划类三项投影：what 取 report.changes、model_groups 取影响面、reload 取 reload_required。"""
    report = report if isinstance(report, dict) else {}
    raw_changes = report.get("changes")
    changes: list = raw_changes if isinstance(raw_changes, list) else []
    missing: list[str] = []
    identity_reason = identity_failure_reason("", report)
    if changes:
        parts = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            op = str(change.get("op") or "")
            target_id = str(change.get("id") or change.get("key") or "")
            parts.append((op + " " + target_id).strip())
        what = f"{len(changes)} 条——" + "；".join(part for part in parts if part) if parts else f"{len(changes)} 条变更"
    else:
        what = ""
        missing.append("改了什么：这份计划没有任何改动")
    if not isinstance(impact, dict) or impact.get("available") is not True:
        reason = impact.get("reason") if isinstance(impact, dict) else None
        if reason in _IDENTITY_IMPACT_CAUSES:
            detail = identity_unreadable_reason(_IDENTITY_IMPACT_CAUSES[reason])
        else:
            detail = f"影响面不可用（{reason}）" if reason else "影响面算不出来"
        model_groups = ""
        missing.append("影响哪些模型组：" + detail)
    else:
        model_groups = _describe_plan_model_groups(changes, impact)
        if not model_groups:
            missing.append("影响哪些模型组：无法归类")
    if identity_reason and not any(identity_reason in item for item in missing):
        missing.append(identity_reason)
    # #481：报告未通过（如组织删除被引用/启用状态阻断）时不可确认，拒绝原因逐条写入 missing。
    report_ok = report.get("ok") is True
    if not report_ok:
        raw_errors = report.get("errors")
        error_items = raw_errors if isinstance(raw_errors, list) else []
        for item in error_items:
            text = str(item)
            if text and text not in missing:
                missing.append(text)
    if "reload_required" not in report or report.get("reload_required") is None:
        reload_line = ""
        missing.append("是否需要重载：计划缺少 reload_required")
    elif report.get("reload_required"):
        timezone_change = any(
            isinstance(change, dict)
            and str(change.get("op") or "") == "setting.upsert"
            and str(change.get("key") or change.get("id") or "") == "usage.day_offset"
            for change in changes
        )
        reload_line = (
            "需要，应用后会自动重载并重建用量日汇总"
            if timezone_change
            else "需要，应用后会自动重载"
        )
    else:
        reload_line = "不需要重载"
    return {
        "what": what,
        "model_groups": model_groups,
        "reload": reload_line,
        "confirmable": bool(report_ok and what and model_groups and reload_line),
        "missing": missing,
    }


# ── 只读预览路由 ────────────────────────────────────────────


def _proposal_preview_permission(
    main, target: str, role: str | None, bound: bool,
) -> tuple[list[str] | None, JSONResponse | None]:
    """跟踪提案忽略/驳回：与执行路由一致，按目标提案类型判权（价格类 price.write，其余 config.write）。"""
    if not _PROPOSAL_ID_RE.match(target):
        return None, JSONResponse({"error": "invalid_tracking_query", "detail": "提案编号非法"}, status_code=422)
    from server.tracking import store as tracking_store
    from server.tracking import workflow as tracking_workflow

    try:
        detail = tracking_store.get_proposal(main.ADMIN_DB, target)
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, tracking_store.TrackingNotReady):
            return None, JSONResponse({"error": "tracking_not_ready", "detail": str(exc)}, status_code=503)
        return None, JSONResponse(
            {"error": "tracking_not_ready", "detail": "跟踪数据读写失败：" + type(exc).__name__},
            status_code=503,
        )
    if detail is None or not isinstance(detail.get("proposal"), dict):
        return None, JSONResponse(
            {"error": "tracking_proposal_not_found", "detail": f"找不到跟踪提案：{target}"},
            status_code=404,
        )
    action = tracking_workflow.proposal_action(detail["proposal"])
    decision = evaluate(role, action, bound=bound)
    if not decision.allowed:
        return None, main._forbidden(action, reason=decision.reason)
    return [action], None


@router.post("/api/confirm/preview")
async def confirm_preview(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json", "confirm_token": None}, status_code=422)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_parameters", "confirm_token": None}, status_code=422)
    kind = body.get("kind")
    if not isinstance(kind, str) or kind not in WRITE_KIND_ACTIONS:
        return JSONResponse({"error": "unknown_kind", "confirm_token": None}, status_code=422)
    target = body.get("target")
    if not isinstance(target, str) or not target.strip():
        return JSONResponse({"error": "missing_target", "confirm_token": None}, status_code=422)
    params = body.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return JSONResponse({"error": "invalid_parameters", "confirm_token": None}, status_code=422)
    role = main._role_of(ctx.get("account_id"))
    bound = False
    if role in ("org_admin", "org_member", "internal_member"):
        try:
            from server.auth import bindings as bindings_module

            bound = bindings_module.bound_ok(main, ctx.get("account_id"))
        except Exception:  # noqa: BLE001
            bound = False
    actions = (WRITE_KIND_ACTIONS[kind], *WRITE_KIND_EXTRA_ACTIONS.get(kind, ()))
    if kind in _PROPOSAL_KINDS:
        checked_actions, problem = _proposal_preview_permission(main, target, role, bound)
        if problem is not None:
            return problem
        actions = tuple(checked_actions or ())
    for action in actions:
        decision = evaluate(role, action, bound=bound)
        if not decision.allowed:
            return main._forbidden(action, reason=decision.reason)
    confirm = build_confirm(kind, target, params)
    token = None
    if confirm.get("confirmable"):
        now = time.time()
        _prune_tokens(now)
        token = secrets.token_urlsafe(24)
        _confirm_tokens[token] = {
            "account_id": str(ctx.get("account_id") or ""),
            "session_id": str(ctx.get("session_id") or ""),
            "kind": kind,
            "target": target,
            "digest": params_digest(params),
            "expires_at": now + CONFIRM_TOKEN_TTL_SECONDS,
            "used": False,
            "confirm": confirm,
        }
    return JSONResponse({"confirm": confirm, "confirm_token": token})
