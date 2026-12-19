"""账号域写操作预填（账号动作与立即备份，从 chat_write 迁出）。"""

from __future__ import annotations

from server.chat.forms.common import (
    ACCOUNT_KIND_TEXT,
    ACCOUNT_STATUS_TEXT,
)
from server.auth.permissions import (
    INTERNAL_ROLES,
    ROLES_ZH,
)
from server.chat.prefills.common import _admin


def _account_row(account_id: str) -> tuple[dict | None, str | None]:
    """只读账号现状（含角色），供账号写表单预填与前置校验。"""
    main = _admin()
    store = main._get_auth_store()
    if store is None:
        return None, "管理库未配置或不可读"
    try:
        row = store.get_account(account_id)
    except Exception as exc:
        if type(exc).__name__ == "AuthError" and getattr(exc, "code", None) == "account_not_found":
            return None, None
        return None, "账号读不了（%s）" % type(exc).__name__
    perm = main._get_permission_store()
    role = None
    if perm is not None:
        try:
            role = perm.get_role(account_id)
        except Exception:
            role = None
    row["role"] = role
    return row, None


def prefill_account_create(args: dict) -> tuple[dict | None, str | None]:
    kind = str(args.get("kind") or "internal").strip() or "internal"
    if kind not in ("internal", "external"):
        return None, "账号类型只能是 internal 或 external"
    role = str(args.get("role") or ("internal_readonly" if kind == "internal" else "")).strip()
    if kind == "internal":
        role = role or "internal_readonly"
        if role not in INTERNAL_ROLES:
            return None, "角色无效：" + role
    else:
        role = ""
    return {
        "login_name": str(args.get("login_name") or "").strip(),
        "kind": kind,
        "role": role,
        "display_name": str(args.get("display_name") or "").strip(),
    }, None


def _account_target(args: dict) -> tuple[dict | None, str | None]:
    account_id = str(args.get("id") or "").strip()
    if not account_id:
        return None, "要给账号编号"
    row, err = _account_row(account_id)
    if err:
        return None, err
    if not row:
        return None, "没有这个账号：" + account_id
    return row, None


def _account_display(row: dict) -> dict:
    role = row.get("role")
    return {
        "id": row.get("id") or "",
        "login_name": row.get("login_name") or "",
        "kind_text": ACCOUNT_KIND_TEXT.get(str(row.get("kind") or ""), str(row.get("kind") or "")),
        "role_text": ROLES_ZH.get(str(role), str(role)) if role else "—",
        "status_text": ACCOUNT_STATUS_TEXT.get(str(row.get("status") or ""), str(row.get("status") or "")),
    }


def prefill_account_disable(args: dict) -> tuple[dict | None, str | None]:
    row, err = _account_target(args)
    if err:
        return None, err
    assert row is not None
    if row.get("status") == "disabled":
        return None, "账号已经停用，不需要重复停用"
    return _account_display(row), None


def prefill_account_enable(args: dict) -> tuple[dict | None, str | None]:
    row, err = _account_target(args)
    if err:
        return None, err
    assert row is not None
    if row.get("status") == "active":
        return None, "账号已经启用，不需要重复启用"
    return _account_display(row), None


def prefill_account_role(args: dict) -> tuple[dict | None, str | None]:
    row, err = _account_target(args)
    if err:
        return None, err
    assert row is not None
    if row.get("kind") != "internal":
        return None, "只有内部账号可以设置内部角色"
    wanted = str(args.get("role") or row.get("role") or "internal_readonly").strip() or "internal_readonly"
    if wanted not in INTERNAL_ROLES:
        return None, "角色无效：" + wanted
    values = _account_display(row)
    values["role"] = wanted
    return values, None


def prefill_account_invite(args: dict) -> tuple[dict | None, str | None]:
    row, err = _account_target(args)
    if err:
        return None, err
    assert row is not None
    if row.get("status") == "active":
        return None, "账号已激活，重发邀请仅适用于待激活或已停用账号"
    return _account_display(row), None


def prefill_account_reset_password(args: dict) -> tuple[dict | None, str | None]:
    row, err = _account_target(args)
    if err:
        return None, err
    assert row is not None
    if row.get("status") != "active":
        return None, "只有已激活账号可由管理员重置密码"
    values = _account_display(row)
    values["hint"] = "确认后在对话框输入你当前的管理员密码与新临时密码；新密码不在对话中显示"
    return values, None


def prefill_backup(args: dict) -> tuple[dict | None, str | None]:
    return {
        "scope": "立即把登记库、身份库、用量库、管理库用 SQLite 一致快照写入所有备份目录；不读取/不返回明文；恢复只在停机窗口用命令行 admin restore",
    }, None
