"""统一邀请业务编排：创建、重发、撤销、列表、授权范围、接受与双库恢复。

- 组织/团队邀请共用 `admin_invitations` 统一记录；令牌只保存 SHA-256，明文只出现在
  创建/重发响应与邮件渲染上下文，不进入列表、审计、日志或任务 payload。
- 组织/团队授权在服务层独立校验（不依赖路由中间件），跨范围与目标不存在统一返回
  `out_of_scope`，避免泄露目标存在性；身份库不可读按失败关闭。
- 邀请接受在管理库单事务内原子消费令牌、匹配/创建账号并建幂等开通任务；已有账号
  只补成员关系并刷新邮箱验证时间，不重置密码或全局角色；新账号为 `external`。
- 开通任务通过 WP04 `provisioning.run_job` 执行，失败保留任务与账号供管理员重试，
  重试不重新消费令牌、不重复创建账号或成员关系。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from server.auth import bindings
from server.auth.store import (
    DISPLAY_NAME_MAX,
    AuthError,
    hash_password,
    normalize_email,
    utc_iso,
    validate_password_policy,
)
from server.onboarding import mail, provisioning
from server.onboarding.store import (
    INVITATION_STATUSES,
    MAIL_TYPES,
    TEMPLATE_KEYS,
)

ORG_INVITE_ROLES = ("org_admin", "org_member")
TEAM_INVITE_ROLES = ("user", "admin")
INVITE_LINK_PREFIX = "/accept-invite#token="
MAX_INITIAL_TEAMS = 100
INVITE_INVALID_MESSAGE = "邀请链接无效，或账号/目标组织与团队已停用。"
IDENTITY_NOT_READY_MESSAGE = "身份数据尚未升级，暂时无法接受邀请，请联系管理员先完成迁移。"

_ROLE_LABELS = {
    "org_admin": "组织管理员",
    "org_member": "组织成员",
    "user": "成员",
    "admin": "管理员",
}
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_REQUIRED_TEAM_COLUMNS = ("id", "organization_id", "enabled")
_REQUIRED_ORG_COLUMNS = ("id", "enabled")


class InvitationError(Exception):
    """带稳定错误码、HTTP 状态码与可选附加字段的邀请领域异常。"""

    def __init__(
        self,
        code: str,
        status: int = 400,
        message: str = "",
        *,
        fields: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message or code)
        self.code = code
        self.status = status
        self.message = message or code
        self.fields = fields
        self.extra = extra


# ── 基础工具 ──────────────────────────────────────────────────────


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _ctx_account_id(ctx: Any) -> str | None:
    if not isinstance(ctx, Mapping):
        return None
    account_id = ctx.get("account_id")
    return str(account_id) if isinstance(account_id, str) and account_id else None


def _out_of_scope() -> InvitationError:
    return InvitationError("out_of_scope", 403, "无权访问该目标。")


def _unavailable() -> InvitationError:
    return InvitationError("invitation_unavailable", 503, "邀请服务暂时不可用。")


def _invite_invalid() -> InvitationError:
    return InvitationError("invite_invalid", 400, INVITE_INVALID_MESSAGE)


def _identity_model_not_ready(main: Any) -> InvitationError | None:
    """统一邀请消费/恢复前检查身份模型就绪（复用 #250 判定）；缺表、缺列或不可读失败关闭。"""
    path = getattr(main, "KEYS_DB", None)
    detail_prefix = "身份库还没有新身份模型表/列"
    if not isinstance(path, str) or not path or not Path(path).exists():
        return InvitationError(
            "identity_model_not_ready", 503, IDENTITY_NOT_READY_MESSAGE,
            extra={"detail": detail_prefix + "，先运行 admin migrate --keys <path> 补齐"},
        )
    from server.usage.key_query import missing_identity_model

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            missing = missing_identity_model(main, conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 身份库不可读按失败关闭
        return InvitationError(
            "identity_model_not_ready", 503, IDENTITY_NOT_READY_MESSAGE,
            extra={"detail": "身份库读不了，先确认可读并运行 admin migrate --keys <path> 补齐"},
        )
    if not missing:
        return None
    return InvitationError(
        "identity_model_not_ready", 503, IDENTITY_NOT_READY_MESSAGE,
        extra={
            "detail": detail_prefix + "（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐",
        },
    )


def _invalid() -> dict[str, Any]:
    return {"valid": False, "reason": "invalid"}


def _role_label(target_type: str, role: str | None) -> str:
    return _ROLE_LABELS.get(role or "", role or "")


def _normalize_email(email: Any) -> str:
    try:
        return normalize_email(email)
    except AuthError as exc:
        raise InvitationError("invalid_email", 422, "邮箱格式无效。") from exc


def _validate_org_role(role: Any) -> str:
    if role is None:
        return "org_member"
    if not isinstance(role, str) or role not in ORG_INVITE_ROLES:
        raise InvitationError("invalid_role", 422, "组织邀请角色无效。")
    return role


def _validate_team_role(role: Any) -> str:
    if role is None:
        return "user"
    if not isinstance(role, str) or role not in TEAM_INVITE_ROLES:
        raise InvitationError("invalid_role", 422, "团队邀请角色无效。")
    return role


def _resolve_display_name(display_name: Any, fallback: str) -> str:
    if display_name is None:
        return fallback
    if not isinstance(display_name, str):
        raise ValueError("invalid display name")
    name = display_name.strip()
    if not name:
        return fallback
    if len(name) > DISPLAY_NAME_MAX:
        raise ValueError("invalid display name")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("invalid display name")
    return name


def _public_error_code(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if _SAFE_CODE_RE.fullmatch(value):
        return value
    return "provisioning_failed"


def _delivery_summary(delivery: Any, *, detailed: bool = False) -> dict[str, Any] | None:
    if not isinstance(delivery, Mapping):
        return None
    if not detailed:
        return {"id": delivery.get("id"), "status": delivery.get("status")}
    return {
        "id": delivery.get("id"),
        "status": delivery.get("status"),
        "attempts": delivery.get("attempts"),
        "last_error": _public_error_code(delivery.get("last_error")),
    }


def _public_invitation(
    record: Mapping[str, Any], delivery: Any = None, *, detailed_delivery: bool = False
) -> dict[str, Any]:
    status = record.get("status")
    error = _public_error_code(record.get("job_last_error")) if status == "failed" else None
    return {
        "id": record.get("id"),
        "target_type": record.get("target_type"),
        "email": record.get("email"),
        "organization_id": record.get("organization_id"),
        "team_id": record.get("team_id"),
        "role": record.get("role"),
        "initial_team_ids": list(record.get("initial_team_ids") or []),
        "status": status,
        "expires_at": record.get("expires_at"),
        "created_by": record.get("created_by"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "consumed_at": record.get("consumed_at"),
        "revoked_at": record.get("revoked_at"),
        "delivery": _delivery_summary(delivery, detailed=detailed_delivery),
        "error": error,
    }


def _audit(
    store: Any,
    ctx: Any,
    event: str,
    *,
    method: str = "invitation",
    result: str = "success",
    detail: dict[str, Any] | None = None,
    target_account_id: str | None = None,
    login_name: str | None = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> None:
    try:
        store.record_auth_event(
            event,
            actor_id=_ctx_account_id(ctx),
            target_account_id=target_account_id,
            login_name=login_name,
            source_ip=source_ip,
            user_agent=user_agent,
            method=method,
            result=result,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


# ── 角色与身份库读取 ──────────────────────────────────────────────


def _stored_role(admin_db: Any, account_id: str) -> str | None:
    if not isinstance(admin_db, str) or not admin_db or not Path(admin_db).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT role FROM admin_account_roles WHERE account_id=?", (account_id,),
        ).fetchone()
        return str(row["role"]) if row is not None and row["role"] is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _resolve_role(main: Any, ctx: Any) -> str | None:
    account_id = _ctx_account_id(ctx)
    if not account_id:
        return None
    role_of = getattr(main, "_role_of", None)
    if callable(role_of):
        try:
            role = role_of(account_id)
        except Exception:  # noqa: BLE001 - 读角色失败按无角色处理
            role = None
        if isinstance(role, str) and role:
            return role
    return _stored_role(getattr(main, "ADMIN_DB", None), account_id)


@contextmanager
def _keys_connection(main: Any) -> Iterator[sqlite3.Connection]:
    path = getattr(main, "KEYS_DB", None)
    if not isinstance(path, str) or not path or not Path(path).exists():
        raise _unavailable()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise _unavailable() from exc
    try:
        yield conn
    except InvitationError:
        raise
    except sqlite3.Error as exc:
        raise _unavailable() from exc
    finally:
        conn.close()


def _row_value(row: sqlite3.Row, key: str) -> Any:
    return row[key] if key in row.keys() else None


def _fetch_org(conn: sqlite3.Connection, org_id: Any) -> dict[str, Any] | None:
    if not isinstance(org_id, str) or not org_id:
        return None
    row = conn.execute("SELECT * FROM organizations WHERE id=?", (org_id,)).fetchone()
    if row is None:
        return None
    if any(column not in row.keys() for column in _REQUIRED_ORG_COLUMNS):
        raise sqlite3.OperationalError("organizations schema incomplete")
    return {
        "id": str(row["id"]),
        "name": (str(_row_value(row, "name") or "") or str(row["id"])),
        "tenant_id": _row_value(row, "tenant_id"),
        "enabled": bool(row["enabled"]),
    }


def _fetch_team(conn: sqlite3.Connection, team_id: Any) -> dict[str, Any] | None:
    if not isinstance(team_id, str) or not team_id:
        return None
    row = conn.execute("SELECT * FROM teams WHERE id=?", (team_id,)).fetchone()
    if row is None:
        return None
    if any(column not in row.keys() for column in _REQUIRED_TEAM_COLUMNS):
        raise sqlite3.OperationalError("teams schema incomplete")
    return {
        "id": str(row["id"]),
        "name": (str(_row_value(row, "name") or "") or str(row["id"])),
        "tenant_id": _row_value(row, "tenant_id"),
        "organization_id": _row_value(row, "organization_id") or None,
        "enabled": bool(row["enabled"]),
    }


def _scope_for_ctx(main: Any, ctx: Any) -> dict[str, Any]:
    try:
        scope = bindings.scope_for_ctx(main, ctx if isinstance(ctx, dict) else None)
    except Exception:  # noqa: BLE001 - 读范围失败按无权限
        return {"invalid": True}
    return scope if isinstance(scope, dict) else {"invalid": True}


def _org_in_admin_scope(main: Any, ctx: Any, org_id: str | None) -> bool:
    if not org_id:
        return False
    scope = _scope_for_ctx(main, ctx)
    if scope.get("unrestricted"):
        return True
    if scope.get("invalid"):
        return False
    return org_id in (scope.get("admin_org_ids") or [])


def _has_enabled_org_membership(main: Any, account_id: str, org_id: str) -> bool:
    with _keys_connection(main) as conn:
        row = conn.execute(
            "SELECT enabled FROM organization_memberships WHERE user_id=? AND organization_id=?",
            (account_id, org_id),
        ).fetchone()
    return row is not None and bool(row["enabled"])


def _find_account_by_email(store: Any, main: Any, email: str) -> dict[str, Any] | None:
    try:
        if store is not None and callable(getattr(store, "find_account_by_email", None)):
            return store.find_account_by_email(email)
        admin_db = getattr(main, "ADMIN_DB", None)
        if not isinstance(admin_db, str) or not admin_db or not Path(admin_db).exists():
            raise _unavailable()
        conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id, kind, login_name, display_name, status, email, email_verified_at "
                "FROM admin_accounts WHERE email=? COLLATE NOCASE",
                (email,),
            ).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None
    except InvitationError:
        raise
    except Exception as exc:  # noqa: BLE001 - 管理库不可读失败关闭
        raise _unavailable() from exc


# ── 授权范围 ──────────────────────────────────────────────────────


def _authorize_org_scope(main: Any, ctx: Any, org_id: Any) -> dict[str, Any]:
    if not isinstance(org_id, str) or not org_id.strip():
        raise _out_of_scope()
    normalized_org = org_id.strip()
    role = _resolve_role(main, ctx)
    if role not in ("platform_admin", "org_admin"):
        raise _out_of_scope()
    if role == "org_admin" and not _org_in_admin_scope(main, ctx, normalized_org):
        raise _out_of_scope()
    with _keys_connection(main) as conn:
        org = _fetch_org(conn, normalized_org)
    if org is None or not org["enabled"]:
        raise _out_of_scope()
    return {"actor_role": role, "organization": org}


def _authorize_team_scope(main: Any, ctx: Any, team_id: Any) -> dict[str, Any]:
    if not isinstance(team_id, str) or not team_id.strip():
        raise _out_of_scope()
    normalized_team = team_id.strip()
    role = _resolve_role(main, ctx)
    account_id = _ctx_account_id(ctx)
    if role not in ("platform_admin", "org_admin", "org_member", "internal_member"):
        raise _out_of_scope()
    with _keys_connection(main) as conn:
        team = _fetch_team(conn, normalized_team)
        if team is None or not team["enabled"]:
            raise _out_of_scope()
        org = None
        if team["organization_id"]:
            org = _fetch_org(conn, team["organization_id"])
            if org is None or not org["enabled"]:
                raise _out_of_scope()
    if role == "org_admin":
        in_admin_scope = _org_in_admin_scope(main, ctx, team["organization_id"])
        if not in_admin_scope and not bindings.is_team_admin(main, account_id, normalized_team):
            raise _out_of_scope()
    elif role in ("org_member", "internal_member"):
        if not bindings.is_team_admin(main, account_id, normalized_team):
            raise _out_of_scope()
    return {"actor_role": role, "team": team, "organization": org}


def _validate_initial_teams(
    main: Any, org_id: str, initial_team_ids: Any,
) -> tuple[list[dict[str, Any]], list[str]]:
    if initial_team_ids is None:
        return [], []
    if isinstance(initial_team_ids, (str, bytes)) or not isinstance(initial_team_ids, (list, tuple)):
        raise InvitationError("invalid_initial_teams", 422, "初始团队列表无效。")
    if len(initial_team_ids) > MAX_INITIAL_TEAMS:
        raise InvitationError("invalid_initial_teams", 422, "初始团队数量过多。")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in initial_team_ids:
        if not isinstance(item, str):
            raise InvitationError("invalid_initial_teams", 422, "初始团队列表无效。")
        team_id = item.strip()
        if not team_id or any(ord(ch) < 32 or ord(ch) == 127 for ch in team_id):
            raise InvitationError("invalid_initial_teams", 422, "初始团队列表无效。")
        if team_id in seen:
            raise InvitationError("invalid_initial_teams", 422, "初始团队不能重复。")
        seen.add(team_id)
        cleaned.append(team_id)
    if not cleaned:
        return [], []
    teams: list[dict[str, Any]] = []
    with _keys_connection(main) as conn:
        for team_id in cleaned:
            team = _fetch_team(conn, team_id)
            if (
                team is None
                or not team["enabled"]
                or team["organization_id"] != org_id
            ):
                raise InvitationError(
                    "invalid_initial_teams", 422, "初始团队无效或不属于该组织。",
                )
            teams.append(team)
    return teams, cleaned


def authorize_org_invitation(
    main: Any, ctx: Any, org_id: Any, initial_team_ids: Any = None,
) -> dict[str, Any]:
    """校验组织邀请操作者范围、目标组织启用状态与初始团队归属。"""
    scope = _authorize_org_scope(main, ctx, org_id)
    org = scope["organization"]
    teams, team_ids = _validate_initial_teams(main, org["id"], initial_team_ids)
    return {
        "actor_role": scope["actor_role"],
        "organization": org,
        "initial_team_ids": team_ids,
        "teams": teams,
    }


def authorize_team_invitation(
    main: Any,
    ctx: Any,
    team_id: Any,
    email: Any,
    *,
    role: Any = None,
    store: Any = None,
) -> dict[str, Any]:
    """校验团队邀请范围、团队管理员边界与邮箱目标资格。

    - 平台超管，或对该团队所属组织有实际管理范围的组织管理员：本范围启用团队，
      可邀请任意邮箱并补组织成员关系；
    - 其余团队管理员（含无该组织管理范围的 org_admin 角色、org_member、
      internal_member）：仅可邀请已有启用账号（挂组织的团队还要求该账号已是本组织
      启用成员），不能新增组织成员，新邮箱/停用账号拒绝；
    - 独立团队：平台超管任意邮箱；团队管理员仅已有启用账号，不补组织成员。
    """
    scope = _authorize_team_scope(main, ctx, team_id)
    role_value = _validate_team_role(role)
    normalized_email = _normalize_email(email)
    actor_role = scope["actor_role"]
    team = scope["team"]
    allow_add_org_member = actor_role == "platform_admin" or (
        actor_role == "org_admin"
        and _org_in_admin_scope(main, ctx, team["organization_id"])
    )
    existing_account: dict[str, Any] | None = None
    if not allow_add_org_member:
        account = _find_account_by_email(store, main, normalized_email)
        if account is None or account.get("status") == "disabled":
            raise _out_of_scope()
        if team["organization_id"]:
            if not _has_enabled_org_membership(main, str(account["id"]), team["organization_id"]):
                raise _out_of_scope()
        existing_account = account
    return {
        "actor_role": actor_role,
        "team": team,
        "organization": scope["organization"],
        "email": normalized_email,
        "role": role_value,
        "allow_add_org_member": allow_add_org_member,
        "existing_account": existing_account is not None,
    }


def _creator_can_add_org_member(
    store: Any, main: Any, invitation: Mapping[str, Any], org_id: str,
) -> bool:
    created_by = invitation.get("created_by")
    if not isinstance(created_by, str) or not created_by:
        return False
    role = _resolve_role(main, {"account_id": created_by})
    if role == "platform_admin":
        return True
    if role == "org_admin":
        return _org_in_admin_scope(main, {"account_id": created_by}, org_id)
    return False


# ── 邮件入队与发布结果 ────────────────────────────────────────────


def _format_expiry(expires_at: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(expires_at)))
    except (TypeError, ValueError, OverflowError):
        return ""


def _inviter_name(store: Any, created_by: str | None) -> str:
    if not isinstance(created_by, str) or not created_by:
        return ""
    try:
        account = store.get_account(created_by)
    except Exception:  # noqa: BLE001
        return ""
    name = account.get("display_name") if isinstance(account, Mapping) else None
    return name if isinstance(name, str) else ""


def _enqueue_invitation_mail(
    store: Any,
    *,
    target_type: str,
    email: str,
    token: str,
    expires_at: int,
    created_by: str | None,
    organization_name: str,
    team_name: str,
    role: str | None,
    related_id: str,
) -> dict[str, Any] | None:
    mail_type = f"{target_type}_invite"
    if mail_type not in MAIL_TYPES or mail_type not in TEMPLATE_KEYS:
        return None
    context = {
        "token": token,
        "recipient_email": email,
        "inviter_name": _inviter_name(store, created_by),
        "expires_at": _format_expiry(expires_at),
        "organization_name": organization_name or "",
        "team_name": team_name or "",
        "role_name": _role_label(target_type, role),
        "invitation_scope": "组织" if target_type == "organization" else "团队",
    }
    try:
        delivery = mail.enqueue_system_mail(
            store,
            mail_type,
            email,
            mail_type,
            context,
            related_kind="invitation",
            related_id=related_id,
        )
    except Exception:  # noqa: BLE001 - 邮件未启用/入队失败时邀请仍有效
        return None
    return _delivery_summary(delivery)


def _issue_invitation(
    store: Any,
    main: Any,
    ctx: Any,
    *,
    target_type: str,
    email: str,
    organization_id: str | None,
    team_id: str | None,
    role: str,
    initial_team_ids: list[str],
    created_by: str | None,
    organization_name: str,
    team_name: str,
    event: str,
    previous_invitation_id: str | None = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    token = secrets.token_urlsafe(32)
    audit_detail: dict[str, Any] = {
        "role": role,
        "delivery_status": None,
    }
    if previous_invitation_id:
        audit_detail["previous_invitation_id"] = previous_invitation_id
    audit = {
        "event": event,
        "actor_id": _ctx_account_id(ctx),
        "source_ip": source_ip,
        "user_agent": user_agent,
        "method": "invitation",
        "result": "success",
        "detail": audit_detail,
    }
    try:
        record = store.create_invitation(
            target_type,
            email,
            _hash_token(token),
            organization_id=organization_id,
            team_id=team_id,
            role=role,
            initial_team_ids=initial_team_ids,
            created_by=created_by,
            audit=audit,
        )
    except AuthError as exc:
        status = exc.status if 400 <= exc.status < 500 else 503
        raise InvitationError(exc.code, status, exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc

    delivery = _enqueue_invitation_mail(
        store,
        target_type=target_type,
        email=email,
        token=token,
        expires_at=int(record["expires_at"]),
        created_by=created_by,
        organization_name=organization_name,
        team_name=team_name,
        role=role,
        related_id=record["id"],
    )
    link = INVITE_LINK_PREFIX + quote(token, safe="")
    return {
        "invitation": _public_invitation(record, delivery),
        "invite": {
            "token": token,
            "link": link,
            "expires_at": record["expires_at"],
        },
        "delivery": delivery,
    }


# ── T025：创建、重发、撤销、列表 ──────────────────────────────────


def create_invitation(
    store: Any,
    main: Any,
    ctx: Any,
    *,
    target_type: str,
    email: Any,
    organization_id: Any = None,
    team_id: Any = None,
    role: Any = None,
    initial_team_ids: Any = None,
    created_by: str | None = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """创建组织或团队邀请，事务内撤销同目标同邮箱旧邀请并返回一次性令牌/链接。"""
    actor_id = _ctx_account_id(ctx)
    creator = created_by if isinstance(created_by, str) and created_by else actor_id
    if target_type == "organization":
        auth = authorize_org_invitation(main, ctx, organization_id, initial_team_ids)
        role_value = _validate_org_role(role)
        normalized_email = _normalize_email(email)
        return _issue_invitation(
            store,
            main,
            ctx,
            target_type="organization",
            email=normalized_email,
            organization_id=auth["organization"]["id"],
            team_id=None,
            role=role_value,
            initial_team_ids=list(auth["initial_team_ids"]),
            created_by=creator,
            organization_name=auth["organization"]["name"],
            team_name="",
            event="invitation_created",
            source_ip=source_ip,
            user_agent=user_agent,
        )
    if target_type == "team":
        auth = authorize_team_invitation(
            main, ctx, team_id, email, role=role, store=store,
        )
        organization = auth["organization"]
        return _issue_invitation(
            store,
            main,
            ctx,
            target_type="team",
            email=auth["email"],
            organization_id=organization["id"] if organization else None,
            team_id=auth["team"]["id"],
            role=auth["role"],
            initial_team_ids=[],
            created_by=creator,
            organization_name=organization["name"] if organization else "",
            team_name=auth["team"]["name"],
            event="invitation_created",
            source_ip=source_ip,
            user_agent=user_agent,
        )
    raise InvitationError("invalid_invitation_target", 400, "邀请目标类型无效。")


def _load_target_invitation(
    store: Any,
    invitation_id: Any,
    *,
    target_type: str,
    organization_id: str | None = None,
    team_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(invitation_id, str) or not invitation_id:
        raise InvitationError("invite_not_found", 404, "邀请不存在。")
    try:
        record = store.get_invitation(invitation_id)
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    if record is None or record.get("target_type") != target_type:
        raise InvitationError("invite_not_found", 404, "邀请不存在。")
    if target_type == "organization" and record.get("organization_id") != organization_id:
        raise InvitationError("invite_not_found", 404, "邀请不存在。")
    if target_type == "team" and record.get("team_id") != team_id:
        raise InvitationError("invite_not_found", 404, "邀请不存在。")
    return record


def _latest_delivery(store: Any, invitation_id: str) -> dict[str, Any] | None:
    try:
        rows = store.list_mail_deliveries(
            related_kind="invitation", related_id=invitation_id, limit=1,
        )
    except Exception:  # noqa: BLE001 - 投递摘要读取失败不影响邀请
        return None
    return rows[0] if rows else None


def resend_invitation(
    store: Any,
    main: Any,
    ctx: Any,
    invitation_id: Any,
    *,
    target_type: str,
    organization_id: Any = None,
    team_id: Any = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """生成新令牌/新邀请记录；旧链接失效由 store.create_invitation 同事务撤销保证。"""
    actor_id = _ctx_account_id(ctx)
    if target_type == "organization":
        scope = _authorize_org_scope(main, ctx, organization_id)
        record = _load_target_invitation(
            store, invitation_id, target_type="organization",
            organization_id=scope["organization"]["id"],
        )
        auth = authorize_org_invitation(
            main, ctx, scope["organization"]["id"], record.get("initial_team_ids") or [],
        )
        role_value = _validate_org_role(record.get("role"))
        normalized_email = _normalize_email(record.get("email"))
        organization_name = auth["organization"]["name"]
        team_name = ""
        resolved_initial_teams = list(auth["initial_team_ids"])
        resolved_org_id: str | None = auth["organization"]["id"]
        resolved_team_id: str | None = None
        resolved_team_name = ""
    elif target_type == "team":
        scope = _authorize_team_scope(main, ctx, team_id)
        record = _load_target_invitation(
            store, invitation_id, target_type="team", team_id=scope["team"]["id"],
        )
        auth = authorize_team_invitation(
            main, ctx, scope["team"]["id"], record.get("email"),
            role=record.get("role"), store=store,
        )
        role_value = auth["role"]
        normalized_email = auth["email"]
        organization = auth["organization"]
        organization_name = organization["name"] if organization else ""
        team_name = auth["team"]["name"]
        resolved_initial_teams = []
        resolved_org_id = organization["id"] if organization else None
        resolved_team_id = auth["team"]["id"]
        resolved_team_name = team_name
    else:
        raise InvitationError("invalid_invitation_target", 400, "邀请目标类型无效。")

    if record.get("consumed_at") is not None:
        raise InvitationError("invite_state_conflict", 409, "邀请已使用，无法重发。")
    creator = record.get("created_by") if isinstance(record.get("created_by"), str) else actor_id
    return _issue_invitation(
        store,
        main,
        ctx,
        target_type=target_type,
        email=normalized_email,
        organization_id=resolved_org_id,
        team_id=resolved_team_id,
        role=role_value,
        initial_team_ids=resolved_initial_teams,
        created_by=creator,
        organization_name=organization_name,
        team_name=resolved_team_name or team_name,
        event="invitation_resent",
        previous_invitation_id=record["id"],
        source_ip=source_ip,
        user_agent=user_agent,
    )


def revoke_invitation(
    store: Any,
    main: Any,
    ctx: Any,
    invitation_id: Any,
    *,
    target_type: str,
    organization_id: Any = None,
    team_id: Any = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """撤销未消费邀请；重复撤销幂等返回，已消费返回 `invite_state_conflict`。"""
    if target_type == "organization":
        scope = _authorize_org_scope(main, ctx, organization_id)
        record = _load_target_invitation(
            store, invitation_id, target_type="organization",
            organization_id=scope["organization"]["id"],
        )
    elif target_type == "team":
        scope = _authorize_team_scope(main, ctx, team_id)
        record = _load_target_invitation(
            store, invitation_id, target_type="team", team_id=scope["team"]["id"],
        )
    else:
        raise InvitationError("invalid_invitation_target", 400, "邀请目标类型无效。")
    if record.get("consumed_at") is not None:
        raise InvitationError("invite_state_conflict", 409, "邀请已使用，无法撤销。")
    detail = {
        "invitation_id": record["id"],
        "target_type": record["target_type"],
        "organization_id": record.get("organization_id"),
        "team_id": record.get("team_id"),
    }
    if record.get("revoked_at") is None:
        audit = {
            "event": "invitation_revoked",
            "actor_id": _ctx_account_id(ctx),
            "source_ip": source_ip,
            "user_agent": user_agent,
            "method": "invitation",
            "result": "success",
            "detail": detail,
        }
        try:
            store.revoke_invitation(record["id"], audit=audit)
            updated = store.get_invitation(record["id"])
        except Exception as exc:  # noqa: BLE001
            raise _unavailable() from exc
        if updated is not None:
            record = updated
    else:
        # 重复撤销无数据变更，保持幂等并尽力记一条审计。
        _audit(
            store, ctx, "invitation_revoked", detail=detail,
            source_ip=source_ip, user_agent=user_agent,
        )
    delivery = _latest_delivery(store, record["id"])
    return {"invitation": _public_invitation(record, delivery, detailed_delivery=True)}


def list_invitations(
    store: Any,
    main: Any,
    ctx: Any,
    *,
    target_type: str,
    organization_id: Any = None,
    team_id: Any = None,
    status: str | None = None,
    email: Any = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """列出目标范围内的邀请历史、状态与投递摘要；绝不返回令牌或哈希。"""
    if target_type == "organization":
        scope = _authorize_org_scope(main, ctx, organization_id)
        filters: dict[str, Any] = {"organization_id": scope["organization"]["id"]}
    elif target_type == "team":
        scope = _authorize_team_scope(main, ctx, team_id)
        filters = {"team_id": scope["team"]["id"]}
    else:
        raise InvitationError("invalid_invitation_target", 400, "邀请目标类型无效。")
    if status is not None and status not in INVITATION_STATUSES:
        raise InvitationError("invalid_invitation_status", 422, "邀请状态无效。")
    normalized_email = None
    if email is not None:
        normalized_email = _normalize_email(email)
    try:
        records = store.list_invitations(
            target_type=target_type,
            email=normalized_email,
            status=status,
            limit=limit,
            **filters,
        )
    except AuthError as exc:
        status_code = exc.status if 400 <= exc.status < 500 else 503
        raise InvitationError(exc.code, status_code, exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    # 按当前邀请逐条读取最新投递摘要，避免累计投递超过批量上限后静默截断。
    return [
        _public_invitation(
            record,
            _latest_delivery(store, record["id"]),
            detailed_delivery=True,
        )
        for record in records
    ]


# ── T028：邀请信息与接受 ──────────────────────────────────────────


def _resolve_invitation_target(
    main: Any, invitation: Mapping[str, Any],
) -> dict[str, Any] | None:
    target_type = invitation.get("target_type")
    if target_type == "organization":
        with _keys_connection(main) as conn:
            org = _fetch_org(conn, invitation.get("organization_id"))
            if org is None or not org["enabled"]:
                return None
            teams: list[dict[str, Any]] = []
            for team_id in invitation.get("initial_team_ids") or []:
                team = _fetch_team(conn, team_id)
                if (
                    team is None
                    or not team["enabled"]
                    or team["organization_id"] != org["id"]
                ):
                    return None
                teams.append(team)
        return {
            "organization": org,
            "organization_name": org["name"],
            "team": None,
            "team_name": None,
            "teams": teams,
        }
    if target_type == "team":
        with _keys_connection(main) as conn:
            team = _fetch_team(conn, invitation.get("team_id"))
            if team is None or not team["enabled"]:
                return None
            org = None
            if team["organization_id"]:
                org = _fetch_org(conn, team["organization_id"])
                if org is None or not org["enabled"]:
                    return None
            if (invitation.get("organization_id") or None) != (team["organization_id"] or None):
                return None
        return {
            "organization": org,
            "organization_name": org["name"] if org else None,
            "team": team,
            "team_name": team["name"],
            "teams": [],
        }
    return None


def get_invite_info_for_accept(store: Any, main: Any, token: Any) -> dict[str, Any]:
    """查询受邀人可看的邀请信息；不返回令牌哈希、密码或已有账号私有字段。"""
    if not isinstance(token, str) or not token:
        return _invalid()
    try:
        record = store.get_invitation_by_token_hash(_hash_token(token))
    except Exception:  # noqa: BLE001
        return _invalid()
    if record is None:
        return _invalid()
    if record.get("target_type") == "account":
        try:
            legacy = store.get_invite_info(token)
        except Exception:  # noqa: BLE001
            return _invalid()
        if not isinstance(legacy, dict) or not legacy.get("valid"):
            return legacy if isinstance(legacy, dict) else _invalid()
        result = dict(legacy)
        result["target_type"] = "account"
        result["requires_password"] = True
        return result

    not_ready = _identity_model_not_ready(main)
    if not_ready is not None:
        return {
            "valid": False,
            "reason": "unavailable",
            "message": IDENTITY_NOT_READY_MESSAGE,
        }

    try:
        now = store.now()
    except Exception:  # noqa: BLE001
        now = 0
    if record.get("consumed_at") is not None:
        if record.get("status") != "failed":
            return {"valid": False, "reason": "used"}
        return _retry_invite_info(main, record)
    if record.get("revoked_at") is not None:
        return _invalid()
    if int(record["expires_at"]) <= int(now):
        return {"valid": False, "reason": "expired"}

    try:
        target = _resolve_invitation_target(main, record)
    except InvitationError:
        return _invalid()
    if target is None:
        return _invalid()
    email = record.get("email")
    if not isinstance(email, str) or not email:
        return _invalid()
    try:
        account = _find_account_by_email(store, main, email)
    except InvitationError:
        return _invalid()
    if account is not None and account.get("status") == "disabled":
        return _invalid()

    organization = target["organization"]
    team = target["team"]
    return {
        "valid": True,
        "reason": "ok",
        "target_type": record["target_type"],
        "email": email,
        "account_id": None,
        "organization_id": organization["id"] if organization else None,
        "organization_name": target["organization_name"],
        "team_id": team["id"] if team else None,
        "team_name": target["team_name"],
        "role": record.get("role"),
        "role_label": _role_label(record["target_type"], record.get("role")),
        "initial_teams": [
            {"id": item["id"], "name": item["name"]} for item in target["teams"]
        ],
        "requires_password": account is None,
        "expires_at": int(record["expires_at"]),
    }


def _retry_invite_info(main: Any, record: Mapping[str, Any]) -> dict[str, Any]:
    """已消费且任务失败的统一邀请：返回可重试态目标摘要，不返回令牌或账号私有字段。"""
    try:
        target = _resolve_invitation_target(main, record)
    except InvitationError:
        target = None
    email = record.get("email")
    if target is None or not isinstance(email, str) or not email:
        return {"valid": False, "reason": "used"}
    organization = target["organization"]
    team = target["team"]
    return {
        "valid": True,
        "reason": "retry",
        "target_type": record["target_type"],
        "email": email,
        "account_id": None,
        "organization_id": organization["id"] if organization else None,
        "organization_name": target["organization_name"],
        "team_id": team["id"] if team else None,
        "team_name": target["team_name"],
        "role": record.get("role"),
        "role_label": _role_label(record["target_type"], record.get("role")),
        "initial_teams": [
            {"id": item["id"], "name": item["name"]} for item in target["teams"]
        ],
        "requires_password": False,
        "expires_at": int(record["expires_at"]),
    }


def _build_accept_ops(
    store: Any,
    main: Any,
    record: Mapping[str, Any],
    target: Mapping[str, Any],
    account_id: str,
    existing_account: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    target_type = record.get("target_type")
    if target_type == "organization":
        organization = target["organization"]
        role = record.get("role") if record.get("role") in ORG_INVITE_ROLES else "org_member"
        # 只有启用中的成员关系才算“已在组织中”：保留既有角色不降权；
        # 停用成员关系视为当前不在组织内，显式组织邀请按邀请角色重新启用写入。
        has_membership = False
        if existing_account is not None:
            has_membership = _has_enabled_org_membership(
                main, account_id, organization["id"],
            )
        if not has_membership:
            ops.append({
                "op": "org.member.upsert",
                "user_id": account_id,
                "organization_id": organization["id"],
                "user_role": role,
                "enabled": True,
            })
        for team in target["teams"]:
            ops.append({
                "op": "team.member.upsert",
                "team_id": team["id"],
                "user_id": account_id,
                "role": "user",
                "enabled": True,
            })
        return ops
    team = target["team"]
    organization = target["organization"]
    role = record.get("role") if record.get("role") in TEAM_INVITE_ROLES else "user"
    if organization is not None:
        # 启用中的组织成员关系不重复写入；停用/不存在时仅平台超管或组织管理员可补写。
        has_membership = False
        if existing_account is not None:
            has_membership = _has_enabled_org_membership(
                main, account_id, organization["id"],
            )
        if not has_membership and _creator_can_add_org_member(
            store, main, record, organization["id"],
        ):
            ops.append({
                "op": "org.member.upsert",
                "user_id": account_id,
                "organization_id": organization["id"],
                "user_role": "org_member",
                "enabled": True,
            })
    ops.append({
        "op": "team.member.upsert",
        "team_id": team["id"],
        "user_id": account_id,
        "role": role,
        "enabled": True,
    })
    return ops


def _provisioning_state(result: Any) -> str:
    status = result.get("status") if isinstance(result, Mapping) else None
    if status == "applied":
        return "applied"
    if status == "failed":
        return "failed"
    return "pending"


async def _recover_consumed_invitation(
    store: Any,
    main: Any,
    record: Mapping[str, Any],
    *,
    change_flow_module: Any = None,
    runner: Any = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any] | None:
    """已消费邀请重开：仅 failed 任务重跑、applied 幂等返回；其他状态仍视为已使用。"""
    invite_id = record.get("id")
    if not isinstance(invite_id, str) or not invite_id:
        return None
    idempotency_key = f"invitation:{invite_id}"
    try:
        job = store.get_onboarding_job_by_idempotency_key(idempotency_key)
    except AuthError:
        return None
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    if not isinstance(job, Mapping):
        return None
    if job.get("source_kind") != "invitation" or str(job.get("source_id") or "") != invite_id:
        return None
    status = str(job.get("status") or "")
    if status not in ("failed", "applied"):
        return None
    payload = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
    account_id = payload.get("account_id") if isinstance(payload, Mapping) else None
    account: Any = None
    if isinstance(account_id, str) and account_id:
        try:
            account = store.get_account(account_id)
        except Exception:  # noqa: BLE001
            account = None
    created_account = payload.get("created_account") if isinstance(payload, Mapping) else None
    if not isinstance(created_account, bool):
        created_account = account is not None
    login_name = ""
    if isinstance(account, Mapping):
        login_name = str(account.get("login_name") or "")
    if not login_name:
        login_name = str(record.get("email") or "")
    state = "applied"
    if status == "failed":
        try:
            result = await provisioning.retry_job(
                store, str(job.get("id") or ""), change_flow_module, runner=runner, main=main,
            )
            state = _provisioning_state(result)
        except Exception:  # noqa: BLE001
            state = "failed"
    detail = {
        "invitation_id": invite_id,
        "target_type": record.get("target_type"),
        "organization_id": record.get("organization_id"),
        "team_id": record.get("team_id"),
        "created_account": created_account,
        "provisioning": state,
        "job_id": job.get("id"),
        "recovered": True,
    }
    _audit(
        store,
        {"account_id": account_id} if isinstance(account_id, str) else None,
        "invitation_accepted",
        target_account_id=account_id if isinstance(account_id, str) else None,
        login_name=login_name or None,
        detail=detail,
        source_ip=source_ip,
        user_agent=user_agent,
    )
    return {
        "accepted": True,
        "created_account": created_account,
        "login_name": login_name,
        "provisioning": state,
    }


async def accept_invitation(
    store: Any,
    main: Any,
    token: Any,
    password: Any = None,
    display_name: Any = None,
    *,
    change_flow_module: Any = None,
    runner: Any = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """接受邀请：旧账号邀请保持原流程；组织/团队邀请原子消费并创建幂等开通任务。"""
    if not isinstance(token, str) or not token:
        raise _invite_invalid()
    token_hash = _hash_token(token)
    try:
        record = store.get_invitation_by_token_hash(token_hash)
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    if record is None:
        raise _invite_invalid()

    if record.get("target_type") == "account":
        try:
            account = store.accept_invite(token, password)
        except AuthError as exc:
            raise InvitationError(exc.code, exc.status, exc.message) from exc
        except Exception as exc:  # noqa: BLE001
            raise _unavailable() from exc
        return {"activated": True, "login_name": account["login_name"]}

    not_ready = _identity_model_not_ready(main)
    if not_ready is not None:
        raise not_ready

    if record.get("consumed_at") is not None:
        recovered = await _recover_consumed_invitation(
            store, main, record,
            change_flow_module=change_flow_module, runner=runner,
            source_ip=source_ip, user_agent=user_agent,
        )
        if recovered is not None:
            return recovered
        raise InvitationError("invite_used", 400, "邀请链接已使用。")
    try:
        now = store.now()
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    if record.get("revoked_at") is not None:
        raise _invite_invalid()
    if int(record["expires_at"]) <= int(now):
        raise InvitationError("invite_expired", 400, "邀请链接已过期。")

    target = _resolve_invitation_target(main, record)
    if target is None:
        raise _invite_invalid()
    email = record.get("email")
    if not isinstance(email, str) or not email:
        raise _invite_invalid()

    existing_account = _find_account_by_email(store, main, email)
    if existing_account is not None and existing_account.get("status") == "disabled":
        raise _invite_invalid()
    created_account = existing_account is None
    account_id = (
        str(existing_account["id"]) if existing_account is not None
        else "u-" + secrets.token_hex(6)
    )
    resolved_display = ""
    password_hash: str | None = None
    if created_account:
        try:
            validate_password_policy(password)
            password_hash = hash_password(password)
        except AuthError as exc:
            status = exc.status if exc.status in (400, 422) else 400
            raise InvitationError(exc.code or "password_policy", status, exc.message) from exc
        try:
            resolved_display = _resolve_display_name(display_name, email.split("@", 1)[0])
        except ValueError as exc:
            raise InvitationError("invalid_display_name", 400, "展示名无效。") from exc

    ops = _build_accept_ops(store, main, record, target, account_id, existing_account)
    organization = target["organization"]
    team = target["team"]
    invite_id = record["id"]
    idempotency_key = f"invitation:{invite_id}"
    job_id = "job_" + secrets.token_hex(8)
    payload = {
        "schema_version": provisioning.PAYLOAD_SCHEMA_VERSION,
        "account_id": account_id,
        "invitation_id": invite_id,
        "target_type": record["target_type"],
        "organization_id": organization["id"] if organization else None,
        "team_id": team["id"] if team else None,
        "role": record.get("role"),
        "initial_team_ids": (
            list(record.get("initial_team_ids") or [])
            if record["target_type"] == "organization"
            else []
        ),
        "created_account": created_account,
        "ops": ops,
    }
    payload_text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    now = store.now()
    now_iso = utc_iso(now)
    created_by = record.get("created_by")
    creator = created_by if isinstance(created_by, str) and created_by else None

    try:
        with store._tx() as conn:
            row = conn.execute(
                "SELECT * FROM admin_invitations WHERE token_hash=?", (token_hash,),
            ).fetchone()
            if row is None:
                raise _invite_invalid()
            current = dict(row)
            if current.get("consumed_at") is not None:
                raise InvitationError("invite_used", 400, "邀请链接已使用。")
            if current.get("revoked_at") is not None:
                raise _invite_invalid()
            if int(current["expires_at"]) <= now:
                raise InvitationError("invite_expired", 400, "邀请链接已过期。")
            updated = conn.execute(
                "UPDATE admin_invitations SET consumed_at=?, updated_at=? "
                "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                (now, now_iso, invite_id, now),
            )
            if updated.rowcount != 1:
                raise InvitationError("invite_used", 400, "邀请链接已使用。")
            if created_account:
                try:
                    conn.execute(
                        "INSERT INTO admin_accounts(id, kind, login_name, display_name, status, "
                        "password_hash, must_change_password, created_by, created_at, email, "
                        "email_verified_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            account_id, "external", email, resolved_display, "active",
                            password_hash, 0, creator, now_iso, email, now_iso,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise InvitationError("email_conflict", 409, "邮箱已被其他账号使用。") from exc
            else:
                conn.execute(
                    "UPDATE admin_accounts SET email_verified_at=? WHERE id=?",
                    (now_iso, account_id),
                )
            conn.execute(
                "UPDATE admin_invitations SET account_id=?, updated_at=? WHERE id=?",
                (account_id, now_iso, invite_id),
            )
            existing_job = conn.execute(
                "SELECT id FROM admin_onboarding_jobs WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if existing_job is not None:
                job_id = str(existing_job["id"])
            else:
                conn.execute(
                    "INSERT INTO admin_onboarding_jobs(id, source_kind, source_id, idempotency_key, "
                    "payload_json, status, attempts, last_error, available_at, lease_until, "
                    "created_at, updated_at, applied_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id, "invitation", invite_id, idempotency_key, payload_text,
                        "pending", 0, None, now, None, now_iso, now_iso, None,
                    ),
                )
    except InvitationError:
        raise
    except sqlite3.Error as exc:
        raise _unavailable() from exc

    try:
        provision_result = await provisioning.run_job(
            store, change_flow_module, job_id, runner=runner, main=main,
        )
        state = _provisioning_state(provision_result)
    except Exception:  # noqa: BLE001 - 任务已落库，保留待重试状态
        state = "pending"

    login_name = email if created_account else str(existing_account["login_name"])
    detail = {
        "invitation_id": invite_id,
        "target_type": record["target_type"],
        "organization_id": organization["id"] if organization else None,
        "team_id": team["id"] if team else None,
        "created_account": created_account,
        "provisioning": state,
        "job_id": job_id,
    }
    _audit(
        store,
        {"account_id": account_id},
        "invitation_accepted",
        target_account_id=account_id,
        login_name=login_name,
        detail=detail,
        source_ip=source_ip,
        user_agent=user_agent,
    )
    return {
        "accepted": True,
        "created_account": created_account,
        "login_name": login_name,
        "provisioning": state,
    }


# ── T029：失败恢复与重试 ──────────────────────────────────────────


def _safe_get_invitation(store: Any, invitation_id: Any) -> dict[str, Any] | None:
    if not isinstance(invitation_id, str) or not invitation_id:
        return None
    try:
        return store.get_invitation(invitation_id)
    except Exception:  # noqa: BLE001
        return None


def _job_id_by_idempotency(store: Any, key: str) -> str | None:
    try:
        with store._ro() as conn:
            row = conn.execute(
                "SELECT id FROM admin_onboarding_jobs WHERE idempotency_key=?", (key,),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    return str(row["id"]) if row is not None else None


def _job_row_raw(store: Any, job_id: str) -> dict[str, Any] | None:
    try:
        with store._ro() as conn:
            row = conn.execute(
                "SELECT id, source_kind, source_id FROM admin_onboarding_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    return dict(row) if row is not None else None


def _retry_result(
    invitation_id: str | None,
    job_id: str | None,
    *,
    provisioning_state: str,
    ok: bool,
    error: str | None,
    retryable: bool,
    invitation: Mapping[str, Any] | None,
) -> dict[str, Any]:
    return {
        "invitation_id": invitation_id,
        "job_id": job_id,
        "provisioning": provisioning_state,
        "ok": ok,
        "error": error,
        "retryable": retryable,
        "invitation_status": invitation.get("status") if invitation else None,
    }


def _authorize_invitation_retry(
    main: Any, ctx: Any, invitation: Mapping[str, Any],
) -> None:
    """按目标邀请范围授权重试：平台超管或目标范围管理员/团队管理员可达。"""
    if _resolve_role(main, ctx) == "platform_admin":
        return
    target_type = invitation.get("target_type")
    if target_type == "organization":
        _authorize_org_scope(main, ctx, invitation.get("organization_id"))
        return
    if target_type == "team":
        _authorize_team_scope(main, ctx, invitation.get("team_id"))
        return
    raise _out_of_scope()


async def retry_invitation_job(
    store: Any,
    main: Any,
    invitation_id: Any = None,
    *,
    job_id: Any = None,
    ctx: Any = None,
    change_flow_module: Any = None,
    runner: Any = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """重试邀请开通任务：仅允许 failed/pending；不重新消费令牌或创建账号。

    邀请编号入口按目标邀请范围授权（平台超管/组织管理员/团队管理员）；
    任务编号入口保持仅平台超管可达（既有任务重试接口）。
    """
    if job_id is not None and ctx is not None and _resolve_role(main, ctx) != "platform_admin":
        raise _out_of_scope()

    target_job_id: str | None = None
    resolved_invitation_id: str | None = None
    job: dict[str, Any] | None = None

    if job_id is not None:
        if not isinstance(job_id, str) or not job_id:
            raise InvitationError("invitation_job_not_found", 404, "开通任务不存在。")
        target_job_id = job_id
    else:
        if not isinstance(invitation_id, str) or not invitation_id:
            raise InvitationError("invite_not_found", 404, "邀请不存在。")
        if invitation_id.startswith("job_"):
            try:
                candidate = store.get_onboarding_job(invitation_id)
            except AuthError:
                candidate = None
            except Exception as exc:  # noqa: BLE001
                raise _unavailable() from exc
            if candidate is not None:
                target_job_id = invitation_id
        if target_job_id is None:
            resolved_invitation_id = invitation_id

    invitation: dict[str, Any] | None = None
    if target_job_id is None:
        assert resolved_invitation_id is not None
        invitation = _safe_get_invitation(store, resolved_invitation_id)
        if invitation is None:
            raise InvitationError("invite_not_found", 404, "邀请不存在。")
        if ctx is not None:
            _authorize_invitation_retry(main, ctx, invitation)
        if invitation.get("revoked_at") is not None and invitation.get("consumed_at") is None:
            raise InvitationError("invite_state_conflict", 409, "邀请已撤销，无法重试开通。")
        if invitation.get("consumed_at") is None:
            raise InvitationError("invite_state_conflict", 409, "邀请尚未接受，无法重试开通。")
        try:
            job = store.get_onboarding_job_by_source("invitation", resolved_invitation_id)
        except AuthError:
            job = None
            target_job_id = _job_id_by_idempotency(
                store, f"invitation:{resolved_invitation_id}",
            )
            if target_job_id is None:
                raise InvitationError("invitation_job_not_found", 404, "开通任务不存在。")
        except Exception as exc:  # noqa: BLE001
            raise _unavailable() from exc
        if job is not None:
            target_job_id = str(job["id"])
        if target_job_id is None:
            raise InvitationError("invitation_job_not_found", 404, "开通任务不存在。")
    else:
        if ctx is not None and _resolve_role(main, ctx) != "platform_admin":
            raise _out_of_scope()
        if not target_job_id:
            raise InvitationError("invitation_job_not_found", 404, "开通任务不存在。")
        try:
            job = store.get_onboarding_job(target_job_id)
        except AuthError:
            raw_row = _job_row_raw(store, target_job_id)
            if raw_row is None or raw_row.get("source_kind") != "invitation":
                raise InvitationError("invitation_job_not_found", 404, "开通任务不存在。")
            resolved_invitation_id = str(raw_row["source_id"])
            invitation = _safe_get_invitation(store, resolved_invitation_id)
            job = None
        except Exception as exc:  # noqa: BLE001
            raise _unavailable() from exc
        else:
            if job is None or job.get("source_kind") != "invitation":
                raise InvitationError("invitation_job_not_found", 404, "开通任务不存在。")
            resolved_invitation_id = str(job["source_id"])
            invitation = _safe_get_invitation(store, resolved_invitation_id)

    if invitation is not None and invitation.get("revoked_at") is not None and invitation.get("consumed_at") is None:
        raise InvitationError("invite_state_conflict", 409, "邀请已撤销，无法重试开通。")

    if job is not None:
        if job.get("status") == "applied":
            return _retry_result(
                resolved_invitation_id,
                target_job_id,
                provisioning_state="applied",
                ok=True,
                error=None,
                retryable=False,
                invitation=invitation,
            )
        if job.get("status") == "running":
            return _retry_result(
                resolved_invitation_id,
                target_job_id,
                provisioning_state="pending",
                ok=False,
                error=None,
                retryable=True,
                invitation=invitation,
            )

    try:
        result = await provisioning.retry_job(
            store, target_job_id, change_flow_module, runner=runner, main=main,
        )
    except Exception:  # noqa: BLE001
        result = {
            "status": "failed",
            "ok": False,
            "error": "provisioning_internal_error",
            "retryable": True,
        }
    state = _provisioning_state(result)
    error = _public_error_code(result.get("error") if isinstance(result, Mapping) else None)
    ok = bool(result.get("ok")) if isinstance(result, Mapping) else False
    retryable = bool(result.get("retryable")) if isinstance(result, Mapping) else False
    updated_invitation = _safe_get_invitation(store, resolved_invitation_id)
    _audit(
        store,
        ctx,
        "invitation_job_retried",
        detail={
            "job_id": target_job_id,
            "invitation_id": resolved_invitation_id,
            "provisioning": state,
            "error": error,
        },
        source_ip=source_ip,
        user_agent=user_agent,
    )
    return _retry_result(
        resolved_invitation_id,
        target_job_id,
        provisioning_state=state,
        ok=ok,
        error=error,
        retryable=retryable,
        invitation=updated_invitation,
    )


async def accept_invitation_for_identity(
    store: Any,
    main: Any,
    identity: Any,
    *,
    change_flow_module: Any = None,
    runner: Any = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any] | None:
    """SSO 首次登录按已验证邮箱匹配并接受有效邀请；无匹配返回 None。

    与 token 邀请接受共享邀请状态机、幂等开通任务和双库边界；新账号无本地密码，
    仅通过外部身份登录。调用方需先确认该外部身份尚未绑定。
    """
    from server.onboarding.identities import IdentityBindingService, eligible_email

    email = eligible_email(identity)
    if not email:
        return None
    try:
        now = store.now()
        with store._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_invitations WHERE email=? COLLATE NOCASE "
                "AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>? "
                "ORDER BY created_at ASC, id ASC LIMIT 1",
                (email, int(now)),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001
        raise _unavailable() from exc
    if row is None:
        return None
    record = dict(row)
    if record.get("target_type") == "account":
        account_id = record.get("account_id")
        if not isinstance(account_id, str) or not account_id:
            raise _invite_invalid()
        account = store.get_account(account_id)
        if account.get("status") == "disabled":
            raise _invite_invalid()
        now_iso = utc_iso(now)
        try:
            with store._tx() as conn:
                updated = conn.execute(
                    "UPDATE admin_invitations SET consumed_at=?, updated_at=? "
                    "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                    (now, now_iso, record["id"], now),
                )
                if updated.rowcount != 1:
                    raise InvitationError("invite_used", 400, "邀请链接已使用。")
                conn.execute(
                    "UPDATE admin_accounts SET status='active', email_verified_at=? WHERE id=?",
                    (now_iso, account_id),
                )
                conn.execute(
                    "UPDATE admin_invitations SET account_id=?, updated_at=? WHERE id=?",
                    (account_id, now_iso, record["id"]),
                )
        except InvitationError:
            raise
        except sqlite3.Error as exc:
            raise _unavailable() from exc
        IdentityBindingService(store).bind(
            identity.provider, identity.subject, account_id,
            email_at_provider=email, verified_at=utc_iso(now),
        )
        _audit(
            store, {"account_id": account_id}, "invitation_accepted", method="sso",
            target_account_id=account_id, login_name=email,
            detail={"invitation_id": record["id"], "target_type": "account", "created_account": False},
            source_ip=source_ip, user_agent=user_agent,
        )
        return {
            "account": store.get_account(account_id), "invitation_id": record["id"],
            "created_account": False, "provisioning": "applied", "job_id": None,
        }

    not_ready = _identity_model_not_ready(main)
    if not_ready is not None:
        raise not_ready

    target = _resolve_invitation_target(main, record)
    if target is None:
        raise _invite_invalid()
    existing_account = _find_account_by_email(store, main, email)
    if existing_account is not None and existing_account.get("status") == "disabled":
        raise _invite_invalid()
    created_account = existing_account is None
    account_id = str(existing_account["id"]) if existing_account is not None else "u-" + secrets.token_hex(6)
    display_name = getattr(identity, "display_name", "") or ""
    try:
        resolved_display = _resolve_display_name(display_name, email.split("@", 1)[0])
    except ValueError as exc:
        raise InvitationError("invalid_display_name", 400, "展示名无效。") from exc
    service = IdentityBindingService(store)
    if existing_account is not None:
        for item in service.list_for_account(account_id):
            if item.get("provider") == identity.provider:
                raise InvitationError("identity_account_conflict", 409, "账号已绑定该提供商。")
    ops = _build_accept_ops(store, main, record, target, account_id, existing_account)
    organization = target["organization"]
    team = target["team"]
    invite_id = record["id"]
    idempotency_key = f"invitation:{invite_id}"
    job_id = "job_" + secrets.token_hex(8)
    payload = {
        "schema_version": provisioning.PAYLOAD_SCHEMA_VERSION,
        "account_id": account_id,
        "invitation_id": invite_id,
        "target_type": record["target_type"],
        "organization_id": organization["id"] if organization else None,
        "team_id": team["id"] if team else None,
        "role": record.get("role"),
        "initial_team_ids": (
            list(record.get("initial_team_ids") or [])
            if record["target_type"] == "organization"
            else []
        ),
        "created_account": created_account,
        "ops": ops,
    }
    payload_text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    now_iso = utc_iso(now)
    creator = record.get("created_by") if isinstance(record.get("created_by"), str) and record.get("created_by") else None
    try:
        with store._tx() as conn:
            current = conn.execute(
                "SELECT * FROM admin_invitations WHERE id=?", (invite_id,),
            ).fetchone()
            if current is None:
                raise _invite_invalid()
            current = dict(current)
            if current.get("consumed_at") is not None:
                raise InvitationError("invite_used", 400, "邀请链接已使用。")
            if current.get("revoked_at") is not None:
                raise _invite_invalid()
            if int(current["expires_at"]) <= now:
                raise InvitationError("invite_expired", 400, "邀请链接已过期。")
            updated = conn.execute(
                "UPDATE admin_invitations SET consumed_at=?, updated_at=? "
                "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                (now, now_iso, invite_id, now),
            )
            if updated.rowcount != 1:
                raise InvitationError("invite_used", 400, "邀请链接已使用。")
            if created_account:
                try:
                    conn.execute(
                        "INSERT INTO admin_accounts(id, kind, login_name, display_name, status, "
                        "password_hash, must_change_password, created_by, created_at, email, "
                        "email_verified_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            account_id, "external", email, resolved_display, "active",
                            None, 0, creator, now_iso, email, now_iso,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise InvitationError("email_conflict", 409, "邮箱已被其他账号使用。") from exc
            else:
                conn.execute(
                    "UPDATE admin_accounts SET email_verified_at=? WHERE id=?",
                    (now_iso, account_id),
                )
            conn.execute(
                "UPDATE admin_invitations SET account_id=?, updated_at=? WHERE id=?",
                (account_id, now_iso, invite_id),
            )
            existing_job = conn.execute(
                "SELECT id FROM admin_onboarding_jobs WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if existing_job is not None:
                job_id = str(existing_job["id"])
            else:
                conn.execute(
                    "INSERT INTO admin_onboarding_jobs(id, source_kind, source_id, idempotency_key, "
                    "payload_json, status, attempts, last_error, available_at, lease_until, "
                    "created_at, updated_at, applied_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id, "invitation", invite_id, idempotency_key, payload_text,
                        "pending", 0, None, now, None, now_iso, now_iso, None,
                    ),
                )
    except InvitationError:
        raise
    except sqlite3.Error as exc:
        raise _unavailable() from exc

    service.bind(
        identity.provider, identity.subject, account_id,
        email_at_provider=email, verified_at=now_iso,
    )
    try:
        provision_result = await provisioning.run_job(
            store, change_flow_module, job_id, runner=runner, main=main,
        )
        state = _provisioning_state(provision_result)
    except Exception:  # noqa: BLE001
        state = "pending"
    _audit(
        store, {"account_id": account_id}, "invitation_accepted", method="sso",
        target_account_id=account_id, login_name=email,
        detail={
            "invitation_id": invite_id, "target_type": record["target_type"],
            "organization_id": organization["id"] if organization else None,
            "team_id": team["id"] if team else None,
            "created_account": created_account, "provisioning": state, "job_id": job_id,
        },
        source_ip=source_ip, user_agent=user_agent,
    )
    return {
        "account": store.get_account(account_id),
        "invitation_id": invite_id,
        "created_account": created_account,
        "provisioning": state,
        "job_id": job_id,
    }
