"""身份模型与密钥生命周期写操作预填：用户、组织成员、团队、团队成员、项目、Agent、密钥后缀。

预填只从身份库读现状（只读连接），不写库；缺表/缺列/不存在都给出明确中文原因。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from server.chat.prefills.common import _admin, _ro


def _keys_path(main) -> tuple[str | None, str | None]:
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return None, "管理面没有接身份库"
    return path, None


def _query(sql: str, params: tuple = ()) -> tuple[dict | None, str | None]:
    main = _admin()
    path, err = _keys_path(main)
    if err:
        return None, err
    try:
        conn = _ro(path)
        try:
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "身份库读不了（%s）" % type(exc).__name__
    return (dict(row) if row else None), None


def _load_row(table: str, ident: str, columns: tuple[str, ...]) -> tuple[dict | None, str | None]:
    """按 id 读一行，带出 columns 里库里实际存在的列（缺列跳过）。"""
    main = _admin()
    path, err = _keys_path(main)
    if err:
        return None, err
    try:
        conn = _ro(path)
        try:
            present = main._optional_columns(conn, table, tuple(columns))
            selected = ["id"] + [column for column in present if column != "id"]
            row = conn.execute(
                "SELECT " + ", ".join(selected) + f" FROM {table} WHERE id = ?", (ident,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "身份库读不了（%s）" % type(exc).__name__
    return (dict(row) if row else None), None


def _table_has_column(table: str, column: str) -> tuple[bool, str | None]:
    main = _admin()
    path, err = _keys_path(main)
    if err:
        return False, err
    try:
        conn = _ro(path)
        try:
            present = main._optional_columns(conn, table, (column,))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, "身份库读不了（%s）" % type(exc).__name__
    return (column in present), None


def _models_text(raw) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (list, tuple)):
        return ", ".join(str(item) for item in raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, list):
        return ", ".join(str(item) for item in parsed)
    return str(raw)


# ─── 用户 ──────────────────────────────────────────────────────────────────

# 用户写操作要求的身份模型（与网关 DisplayColumns、/api/users 的 _identity_model_ready 同口径）。
_IDENTITY_MODEL_TABLES = {
    "users": ("id", "tenant_id", "kind", "login_name", "display_name", "enabled", "status"),
    "organization_memberships": ("user_id", "organization_id", "user_role", "enabled"),
    "teams": ("id", "tenant_id", "organization_id", "name", "team_alias", "description", "enabled"),
    "team_memberships": ("team_id", "user_id", "role", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "project_alias", "name", "description", "enabled"),
    "agents": ("id", "tenant_id", "name", "enabled", "kill_switch"),
}
_KEY_OWNERSHIP_COLUMNS = (
    "user_id",
    "organization_id",
    "team_id",
    "project_id",
    "agent_id",
    "is_service_account",
)


def _identity_model_error() -> str | None:
    """身份模型没就绪（缺表或缺密钥归属列）时返回统一迁移提示；就绪返回 None。"""
    main = _admin()
    path, err = _keys_path(main)
    if err:
        return err
    try:
        conn = _ro(path)
        try:
            missing: list[str] = []
            for table, columns in _IDENTITY_MODEL_TABLES.items():
                present = set(main._optional_columns(conn, table, columns))
                if not set(columns).issubset(present):
                    missing.append(table)
            key_columns = set(main._optional_columns(conn, "virtual_keys", _KEY_OWNERSHIP_COLUMNS))
            if not set(_KEY_OWNERSHIP_COLUMNS).issubset(key_columns):
                missing.append("virtual_keys(新归属列)")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return "身份库读不了（%s）" % type(exc).__name__
    if not missing:
        return None
    return "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐"


def _user_row(user_id: str) -> tuple[dict | None, str | None]:
    return _load_row("users", user_id, ("tenant_id", "kind", "login_name", "display_name", "enabled", "status"))


def prefill_user_upsert(args: dict) -> tuple[dict | None, str | None]:
    user_id = str(args.get("id") or "").strip()
    if not user_id:
        return None, "要给用户编号"
    model_error = _identity_model_error()
    if model_error:
        return None, model_error
    row, err = _user_row(user_id)
    if err:
        return None, err
    if row:
        status = row.get("status") or "active"
        return {
            "id": user_id,
            "kind": row.get("kind") or "internal",
            "login_name": row.get("login_name") or "",
            "display_name": row.get("display_name") or "",
            # 旧矛盾行按 status 归一启用，避免原样回写矛盾值（#137）
            "enabled": status == "active",
            "status": status,
        }, None
    return {
        "id": user_id,
        "kind": str(args.get("kind") or "internal"),
        "login_name": str(args.get("login_name") or ""),
        "display_name": str(args.get("display_name") or ""),
        "enabled": True,
        "status": "active",
    }, None


def _user_target(args: dict) -> tuple[dict | None, str | None]:
    user_id = str(args.get("id") or "").strip()
    if not user_id:
        return None, "要给用户编号"
    row, err = _user_row(user_id)
    if err:
        return None, err
    if not row:
        return None, "没有这个用户：" + user_id
    return {
        "id": user_id,
        "login_name": row.get("login_name") or "",
        "display_name": row.get("display_name") or "",
        "status": row.get("status") or "active",
        "enabled": bool(row.get("enabled")),
    }, None


def _user_target_ready(args: dict) -> tuple[dict | None, str | None]:
    model_error = _identity_model_error()
    if model_error:
        return None, model_error
    return _user_target(args)


def prefill_user_disable(args: dict) -> tuple[dict | None, str | None]:
    return _user_target_ready(args)


def prefill_user_enable(args: dict) -> tuple[dict | None, str | None]:
    return _user_target_ready(args)


def prefill_user_delete(args: dict) -> tuple[dict | None, str | None]:
    return _user_target(args)


# ─── 组织 ──────────────────────────────────────────────────────────────────


def prefill_org_delete(args: dict) -> tuple[dict | None, str | None]:
    org_id = str(args.get("id") or "").strip()
    if not org_id:
        return None, "要给组织编号"
    row, err = _load_row("organizations", org_id, ("name", "kind", "enabled"))
    if err:
        return None, err
    if not row:
        return None, "没有这个组织：" + org_id
    return {
        "id": org_id,
        "name": row.get("name") or "",
        "kind": row.get("kind") or "internal",
        "enabled": bool(row.get("enabled")),
    }, None


# ─── 组织成员关系 ────────────────────────────────────────────────────────────


def _org_member_existing(user_id: str, organization_id: str) -> tuple[dict | None, str | None]:
    return _query(
        "SELECT user_role, enabled FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
        (user_id, organization_id),
    )


def prefill_org_member_upsert(args: dict) -> tuple[dict | None, str | None]:
    user_id = str(args.get("user_id") or "").strip()
    organization_id = str(args.get("organization_id") or "").strip()
    if not user_id or not organization_id:
        return None, "要给用户编号和组织编号"
    existing, err = _org_member_existing(user_id, organization_id)
    if err:
        return None, err
    return {
        "user_id": user_id,
        "organization_id": organization_id,
        "user_role": (existing or {}).get("user_role") or str(args.get("user_role") or "org_member"),
        "enabled": bool((existing or {}).get("enabled", True)),
    }, None


def prefill_org_member_remove(args: dict) -> tuple[dict | None, str | None]:
    user_id = str(args.get("user_id") or "").strip()
    organization_id = str(args.get("organization_id") or "").strip()
    if not user_id or not organization_id:
        return None, "要给用户编号和组织编号"
    existing, err = _org_member_existing(user_id, organization_id)
    if err:
        return None, err
    if not existing:
        return None, "这个用户不在该组织中"
    return {
        "user_id": user_id,
        "organization_id": organization_id,
        "user_role": existing.get("user_role") or "org_member",
        "enabled": bool(existing.get("enabled")),
    }, None


# ─── 团队 ──────────────────────────────────────────────────────────────────


def _team_row(team_id: str) -> tuple[dict | None, str | None]:
    return _load_row(
        "teams", team_id, ("tenant_id", "organization_id", "name", "team_alias", "description", "models", "enabled")
    )


def prefill_team_upsert(args: dict) -> tuple[dict | None, str | None]:
    team_id = str(args.get("id") or "").strip()
    if not team_id:
        return None, "要给团队编号"
    row, err = _team_row(team_id)
    if err:
        return None, err
    supported, err = _table_has_column("teams", "models")
    if err:
        return None, err
    if row:
        return {
            "id": team_id,
            "organization_id": row.get("organization_id") or "",
            "name": row.get("name") or "",
            "team_alias": row.get("team_alias") or "",
            "description": row.get("description") or "",
            "models": _models_text(row.get("models")),
            "models_supported": "1" if supported else "0",
            "enabled": bool(row.get("enabled")),
        }, None
    return {
        "id": team_id,
        "organization_id": str(args.get("organization_id") or ""),
        "name": str(args.get("name") or ""),
        "team_alias": str(args.get("team_alias") or ""),
        "description": str(args.get("description") or ""),
        "models": str(args.get("models") or ""),
        "models_supported": "1" if supported else "0",
        "enabled": True,
    }, None


def _team_target(args: dict) -> tuple[dict | None, str | None]:
    team_id = str(args.get("id") or "").strip()
    if not team_id:
        return None, "要给团队编号"
    row, err = _team_row(team_id)
    if err:
        return None, err
    if not row:
        return None, "没有这个团队：" + team_id
    return {
        "id": team_id,
        "name": row.get("name") or "",
        "organization_id": row.get("organization_id") or "",
        "enabled": bool(row.get("enabled")),
    }, None


def prefill_team_disable(args: dict) -> tuple[dict | None, str | None]:
    return _team_target(args)


def prefill_team_enable(args: dict) -> tuple[dict | None, str | None]:
    return _team_target(args)


def prefill_team_delete(args: dict) -> tuple[dict | None, str | None]:
    return _team_target(args)


def prefill_team_member_upsert(args: dict) -> tuple[dict | None, str | None]:
    team_id = str(args.get("team_id") or "").strip()
    user_id = str(args.get("user_id") or "").strip()
    if not team_id or not user_id:
        return None, "要给团队编号和用户编号"
    existing, err = _query(
        "SELECT role, enabled FROM team_memberships WHERE team_id = ? AND user_id = ?", (team_id, user_id)
    )
    if err:
        return None, err
    return {
        "team_id": team_id,
        "user_id": user_id,
        "role": (existing or {}).get("role") or str(args.get("role") or "user"),
        "enabled": bool((existing or {}).get("enabled", True)),
    }, None


def prefill_team_member_remove(args: dict) -> tuple[dict | None, str | None]:
    team_id = str(args.get("team_id") or "").strip()
    user_id = str(args.get("user_id") or "").strip()
    if not team_id or not user_id:
        return None, "要给团队编号和用户编号"
    existing, err = _query(
        "SELECT role, enabled FROM team_memberships WHERE team_id = ? AND user_id = ?", (team_id, user_id)
    )
    if err:
        return None, err
    if not existing:
        return None, "这个用户不在该团队里"
    return {
        "team_id": team_id,
        "user_id": user_id,
        "role": existing.get("role") or "user",
        "enabled": bool(existing.get("enabled")),
    }, None


# ─── 项目 ──────────────────────────────────────────────────────────────────


def _project_row(project_id: str) -> tuple[dict | None, str | None]:
    return _load_row(
        "projects", project_id, ("tenant_id", "team_id", "project_alias", "name", "description", "models", "enabled")
    )


def prefill_project_upsert(args: dict) -> tuple[dict | None, str | None]:
    project_id = str(args.get("id") or "").strip()
    if not project_id:
        return None, "要给项目编号"
    row, err = _project_row(project_id)
    if err:
        return None, err
    supported, err = _table_has_column("projects", "models")
    if err:
        return None, err
    if row:
        return {
            "id": project_id,
            "team_id": row.get("team_id") or "",
            "project_alias": row.get("project_alias") or "",
            "name": row.get("name") or "",
            "description": row.get("description") or "",
            "models": _models_text(row.get("models")),
            "models_supported": "1" if supported else "0",
            "enabled": bool(row.get("enabled")),
        }, None
    team_id = str(args.get("team_id") or "").strip()
    if not team_id:
        return None, "新建项目要给所属团队（team_id）"
    return {
        "id": project_id,
        "team_id": team_id,
        "project_alias": str(args.get("project_alias") or ""),
        "name": str(args.get("name") or ""),
        "description": str(args.get("description") or ""),
        "models": str(args.get("models") or ""),
        "models_supported": "1" if supported else "0",
        "enabled": True,
    }, None


def _project_target(args: dict) -> tuple[dict | None, str | None]:
    project_id = str(args.get("id") or "").strip()
    if not project_id:
        return None, "要给项目编号"
    row, err = _project_row(project_id)
    if err:
        return None, err
    if not row:
        return None, "没有这个项目：" + project_id
    return {
        "id": project_id,
        "name": row.get("name") or "",
        "team_id": row.get("team_id") or "",
        "enabled": bool(row.get("enabled")),
    }, None


def prefill_project_disable(args: dict) -> tuple[dict | None, str | None]:
    return _project_target(args)


def prefill_project_delete(args: dict) -> tuple[dict | None, str | None]:
    return _project_target(args)


# ─── Agent ─────────────────────────────────────────────────────────────────


def _agent_row(agent_id: str) -> tuple[dict | None, str | None]:
    return _load_row("agents", agent_id, ("tenant_id", "name", "enabled", "kill_switch"))


def prefill_agent_upsert(args: dict) -> tuple[dict | None, str | None]:
    agent_id = str(args.get("id") or "").strip()
    if not agent_id:
        return None, "要给 Agent 编号"
    row, err = _agent_row(agent_id)
    if err:
        return None, err
    if row:
        return {
            "id": agent_id,
            "name": row.get("name") or "",
            "enabled": bool(row.get("enabled")),
            "kill_switch": bool(row.get("kill_switch")),
        }, None
    return {
        "id": agent_id,
        "name": str(args.get("name") or ""),
        "enabled": True,
        "kill_switch": False,
    }, None


def _agent_target(args: dict) -> tuple[dict | None, str | None]:
    agent_id = str(args.get("id") or "").strip()
    if not agent_id:
        return None, "要给 Agent 编号"
    row, err = _agent_row(agent_id)
    if err:
        return None, err
    if not row:
        return None, "没有这个 Agent：" + agent_id
    return {
        "id": agent_id,
        "name": row.get("name") or "",
        "enabled": bool(row.get("enabled")),
        "kill_switch": bool(row.get("kill_switch")),
    }, None


def prefill_agent_disable(args: dict) -> tuple[dict | None, str | None]:
    return _agent_target(args)


def prefill_agent_enable(args: dict) -> tuple[dict | None, str | None]:
    return _agent_target(args)


# ─── 密钥后缀操作 ────────────────────────────────────────────────────────────


def _key_target(args: dict, columns: tuple[str, ...]) -> tuple[dict | None, str | None]:
    key_id = str(args.get("id") or "").strip()
    if not key_id:
        return None, "要给密钥编号"
    row, err = _load_row("virtual_keys", key_id, columns)
    if err:
        return None, err
    if not row:
        return None, "没有这把密钥：" + key_id
    return row, None


def prefill_key_set_note(args: dict) -> tuple[dict | None, str | None]:
    row, err = _key_target(args, ("key_prefix", "note"))
    if err:
        return None, err
    return {
        "id": str(args.get("id") or "").strip(),
        "key_prefix": row.get("key_prefix") or "",
        "note": row.get("note") or "",
    }, None


def prefill_key_set_alias(args: dict) -> tuple[dict | None, str | None]:
    row, err = _key_target(args, ("key_prefix", "key_alias"))
    if err:
        return None, err
    if "key_alias" not in row:
        return None, "身份库还没有密钥别名列，先运行 admin migrate --keys <path> 补齐"
    return {
        "id": str(args.get("id") or "").strip(),
        "key_prefix": row.get("key_prefix") or "",
        "key_alias": row.get("key_alias") or "",
    }, None


def _key_toggle_target(args: dict) -> tuple[dict | None, str | None]:
    row, err = _key_target(args, ("key_prefix", "key_alias", "blocked", "enabled"))
    if err:
        return None, err
    if "blocked" not in row:
        return None, "身份库还没有密钥封禁列，先运行 admin migrate --keys <path> 补齐"
    return {
        "id": str(args.get("id") or "").strip(),
        "key_prefix": row.get("key_prefix") or "",
        "key_alias": row.get("key_alias") or "",
        "blocked": bool(row.get("blocked")),
        "enabled": bool(row.get("enabled")),
    }, None


def prefill_key_set_expiry(args: dict) -> tuple[dict | None, str | None]:
    row, err = _key_target(args, ("key_prefix", "expires_at"))
    if err:
        return None, err
    if "expires_at" not in row:
        return None, "身份库还没有密钥到期列，先运行 admin migrate --keys <path> 补齐"
    expires_at = str(row.get("expires_at") or "")
    explicit = args.get("expires_at")
    if explicit is None:
        # 回显库内原到期（含已过期原值），不自动置空；草稿校验允许回显过去时间，完整提交仍拦。
        suggested = expires_at
    else:
        suggested = str(explicit)
        if suggested.strip():
            try:
                parsed = datetime.fromisoformat(suggested.strip().replace("Z", "+00:00"))
            except ValueError:
                parsed = None
            if (
                parsed is not None
                and parsed.tzinfo is not None
                and parsed <= datetime.now(timezone.utc)
            ):
                return None, "到期时间必须晚于当前时刻；留空表示永不过期"
    return {
        "id": str(args.get("id") or "").strip(),
        "key_prefix": row.get("key_prefix") or "",
        "current_expires_at": expires_at or "永不过期",
        "expires_at": suggested,
    }, None


def prefill_key_block(args: dict) -> tuple[dict | None, str | None]:
    return _key_toggle_target(args)


def prefill_key_unblock(args: dict) -> tuple[dict | None, str | None]:
    return _key_toggle_target(args)


def prefill_key_delete(args: dict) -> tuple[dict | None, str | None]:
    row, err = _key_target(args, ("key_prefix", "key_alias", "enabled"))
    if err:
        return None, err
    return {
        "id": str(args.get("id") or "").strip(),
        "key_prefix": row.get("key_prefix") or "",
        "key_alias": row.get("key_alias") or "",
        "enabled": bool(row.get("enabled")),
    }, None
