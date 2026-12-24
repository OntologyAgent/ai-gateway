"""权限与账号变更审计视图（M9.10 / M14.10）。

把管理库 `admin_auth_events` 里的账号与权限类事件转成与登记库 `admin_changes` 同形状的
审计行，供 `GET /api/changes` 合并展示并标明来源；只做只读视图，不写库。

边界：
- 只挑权限 / 账号生命周期相关事件（角色、账号新建/停用/启用、重置密码、邀请、撤销会话）；
  登录成功/失败、退出、改密、再认证等留在 `GET /api/auth/events`（会话与认证审计），
  不混进变更记录以免高频登录把配置变更挤出列表。
- 只从事件里提取白名单字段生成差异（角色、类型、状态、是否须改密、撤销会话数），
  从不把 detail 原样透出；口令、令牌、哈希永不出现。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from server.auth.permissions import ROLES_ZH

logger = logging.getLogger("agw.permission_audit")

SOURCE = "admin_auth_events"

# 事件名 → 对应写操作名（与页面按钮 / 动作权限的命名风格一致）
PERMISSION_EVENTS: dict[str, str] = {
    "role_changed": "account.role",
    "account_created": "account.create",
    "account_disabled": "account.disable",
    "account_enabled": "account.enable",
    "password_reset": "account.reset_password",
    "invite_issued": "account.invite",
    "session_revoked": "session.revoke",
    "binding_set": "account.binding",
    "binding_removed": "account.binding_remove",
}
EVENT_NAMES: tuple[str, ...] = tuple(PERMISSION_EVENTS)

KIND_LABELS = {"internal": "内部账号", "external": "外部账号"}
STATUS_LABELS = {"active": "启用中", "disabled": "已停用", "invited": "待激活"}


def _role_label(value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = str(value)
    return ROLES_ZH.get(text, text)


def _kind_label(value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = str(value)
    return KIND_LABELS.get(text, text)


def _status_label(value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = str(value)
    return STATUS_LABELS.get(text, text)


def _detail_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def event_to_change(event: dict[str, Any]) -> dict[str, Any] | None:
    """单条认证事件 → 变更记录行；不属于权限类事件返回 None。"""
    name = str(event.get("event") or "")
    op = PERMISSION_EVENTS.get(name)
    if op is None:
        return None
    detail = _detail_dict(event.get("detail"))
    target = (
        event.get("target_login")
        or event.get("login_name")
        or event.get("target_account_id")
        or "—"
    )
    target = str(target)
    actor = (
        event.get("actor_login")
        or event.get("actor_display")
        or event.get("actor_id")
        or "系统"
    )
    actor = str(actor)
    diff: dict[str, list[Any]] = {}

    if name == "role_changed":
        before = _role_label(detail.get("before"))
        after = _role_label(detail.get("after"))
        reason = "角色变更：" + (before or "无角色") + " → " + (after or "无角色")
        if detail.get("before") is not None or detail.get("after") is not None:
            diff["role"] = [before, after]
    elif name == "account_created":
        kind = _kind_label(detail.get("kind"))
        role = _role_label(detail.get("role"))
        extras = [item for item in (kind, ("初始角色 " + role) if role else None) if item]
        reason = "创建账号 " + target + ("（" + "，".join(extras) + "）" if extras else "")
        if kind is not None:
            diff["kind"] = [None, kind]
        if role is not None:
            diff["role"] = [None, role]
    elif name in ("account_disabled", "account_enabled"):
        action = "停用" if name == "account_disabled" else "启用"
        reason = action + "账号 " + target
        before = _status_label(detail.get("status_before"))
        after = _status_label(detail.get("status_after")) or ("已停用" if name == "account_disabled" else "启用中")
        if before is not None:
            diff["status"] = [before, after]
    elif name == "password_reset":
        reason = "重置账号密码 " + target + "（下次登录须改密，撤销全部会话）"
        before_raw = detail.get("must_change_password_before")
        after_raw = detail.get("must_change_password_after")
        if before_raw is not None or after_raw is not None:
            before = "是" if bool(before_raw) else "否"
            after = "是" if (True if after_raw is None else bool(after_raw)) else "否"
            diff["must_change_password"] = [before, after]
    elif name == "invite_issued":
        if detail.get("created_account"):
            reason = "发出邀请 " + target
        else:
            reason = "重发邀请 " + target
    elif name in ("binding_set", "binding_removed"):
        def summarize(value: Any) -> str | None:
            if not isinstance(value, dict) or not value.get("org_id"):
                return None
            role = _role_label(value.get("role")) or value.get("role")
            if value.get("scope_kind") == "project":
                projects = value.get("project_ids") or []
                return f"{value.get('org_id')}（{role}，项目：{','.join(str(p) for p in projects) or '无'}）"
            return f"{value.get('org_id')}（{role}）"

        before = summarize(detail.get("before"))
        after = summarize(detail.get("after"))
        if name == "binding_removed":
            reason = "解除账号组织绑定 " + target + ("（原：" + before + "）" if before else "")
        else:
            reason = "绑定账号到组织 " + target + "：" + (after or "—") + ("（原：" + before + "）" if before else "")
        if before is not None or after is not None:
            diff["binding"] = [before, after]
    else:  # session_revoked
        others = detail.get("revoked_others")
        if isinstance(others, int) and others > 0:
            reason = "撤销其他会话 " + target + "（" + str(others) + " 个）"
        else:
            reason = "撤销会话 " + target

    changes: list[dict[str, Any]] = []
    if diff:
        changes.append({"op": op, "id": target, "diff": diff})
    result = "applied" if event.get("result") == "success" else "rejected"
    return {
        "change_id": "auth-" + str(event.get("id")),
        "ts": event.get("ts") or "",
        "actor": actor,
        "source_ip": event.get("source_ip"),
        "reason": reason,
        "result": result,
        "ops": [{"op": op, "id": target}],
        "category": "permission",
        "scope": None,
        "detail": reason,
        "changes": changes,
        "source": SOURCE,
    }


def permission_changes(db_path: str | Path, *, limit: int = 200) -> list[dict[str, Any]]:
    """从管理库读权限类审计事件并转成变更记录行（新到旧）；读不了按空列表处理。"""
    if not db_path or not Path(db_path).exists():
        return []
    safe_limit = max(1, min(int(limit), 200))
    placeholders = ",".join("?" for _ in EVENT_NAMES)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT e.id, e.ts, e.event, e.actor_id, e.target_account_id, e.login_name, "
                "e.source_ip, e.method, e.result, e.detail, "
                "a.login_name AS actor_login, a.display_name AS actor_display, "
                "t.login_name AS target_login, t.display_name AS target_display "
                "FROM admin_auth_events e "
                "LEFT JOIN admin_accounts a ON a.id = e.actor_id "
                "LEFT JOIN admin_accounts t ON t.id = e.target_account_id "
                f"WHERE e.event IN ({placeholders}) ORDER BY e.id DESC LIMIT ?",
                (*EVENT_NAMES, safe_limit),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("permission audit read failed: %s", type(exc).__name__)
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        converted = event_to_change(dict(row))
        if converted is not None:
            out.append(converted)
    return out
