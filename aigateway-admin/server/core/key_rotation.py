"""轮换密钥的只读共用助手（#209）：旧密钥快照、状态拒绝文案与变更文档轮换前置。

对话预填（`chat/prefills/config_prefills.py`）与共用写入链路（`system/change_flow.py` 的
`_check_ops_permission`）共用这里的口径；本模块只读身份库，不写库、不签令牌、不调用网关。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from server.core.db import readonly_connect
from server.core.key_status import _load_key_status_maps, _new_model_key_status
from server.core.read_helpers import _optional_columns, _rfc3339_unix

# 预填与前置读取旧密钥需要的列（老库可能缺其中部分；缺到期列按既有口径拒绝/跳过）。
_KEY_ROTATE_COLUMNS = (
    "key_prefix",
    "expires_at",
    "default_project_id",
    "default_application_id",
    "default_tool_id",
    "user_id",
    "team_id",
    "organization_id",
    "agent_id",
    "is_service_account",
    "project_id",
    "blocked",
    "tenant_id",
)

OUT_OF_SCOPE_MESSAGE = "密钥不存在或不在可操作范围"
UPPER_ORIGINAL_DETAIL = "旧密钥新到期不能晚于原到期（原到期更早时保持原到期，不延长）"
UPPER_GRACE_CAP_DETAIL = "旧密钥新到期不能晚于当前时刻加 8760 小时（宽限期上限）"
GRACE_CAP_HOURS = 8760


def _missing_identity_model(main, conn) -> list[str]:
    from server.usage import routes as usage_routes

    return list(usage_routes._missing_identity_model(main, conn)) or ["organizations"]


def identity_model_not_ready_error(missing: list[str]) -> str:
    return "身份库缺少新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐"


def load_rotate_snapshot(
    main, key_id: str, connect=readonly_connect
) -> tuple[dict | None, dict | None, str | None]:
    """轮换预填读取旧密钥快照：同一连接读旧密钥行与新身份模型映射；缺到期列或旧身份模型失败关闭。"""
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return None, None, "管理面没有接身份库"
    try:
        conn = connect(path)
        try:
            cols = _optional_columns(conn, "virtual_keys", _KEY_ROTATE_COLUMNS)
            extra = "".join(", " + column for column in cols)
            row = conn.execute(
                "SELECT id, enabled" + extra + " FROM virtual_keys WHERE id = ?", (key_id,)
            ).fetchone()
            status_maps = _load_key_status_maps(conn)
            missing: list[str] = []
            if status_maps is None:
                missing = _missing_identity_model(main, conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, None, "身份库读不了（%s）" % type(exc).__name__
    if "expires_at" not in cols:
        return None, None, "密钥库没有到期列，不能轮换（先给 virtual_keys 补 expires_at 列并重启网关）"
    if row is None:
        return None, None, None
    if status_maps is None:
        return None, None, identity_model_not_ready_error(missing)
    return dict(row), status_maps, None


def rotate_status_reason(status: str, row: dict) -> str:
    """非 active 旧密钥的轮换拒绝原因：对话预填与直接提交共用，逐字一致。"""
    if status == "revoked":
        return "这把密钥已停用或吊销，不能轮换"
    if status == "blocked":
        return "这把密钥已被临时封禁，解封后才能轮换"
    if status == "expired":
        return "这把密钥已经过期（%s），不能轮换" % str(row.get("expires_at") or "")
    from server.chat.tools import STATUS_TEXT

    return "这把密钥当前状态为「%s」，不能轮换" % STATUS_TEXT.get(status, status)


def _rotation_targets(ops: list) -> list[dict] | None:
    """同一文档同时含 key.create 与 key.set_expiry 才算轮换组合；返回其中全部 key.set_expiry 操作。"""
    dict_ops = [op for op in ops if isinstance(op, dict)]
    names = {str(op.get("op") or "") for op in dict_ops}
    if "key.create" not in names or "key.set_expiry" not in names:
        return None
    return [op for op in dict_ops if op.get("op") == "key.set_expiry"]


def _target_in_scope(conn, scope: dict | None, role: str, row: dict) -> bool:
    """绑定角色对旧密钥的写范围：与 `_scope_problem.check_key` 同一判据。"""
    if scope is None or scope.get("unrestricted"):
        return True
    org_ids = set(scope.get("org_ids") or ([scope["org_id"]] if scope.get("org_id") else []))
    if scope.get("invalid") or not org_ids:
        return False
    key_team = row.get("team_id")
    key_org = row.get("organization_id")
    if key_org is None and key_team:
        team_rows = conn.execute("SELECT organization_id FROM teams WHERE id = ?", (key_team,)).fetchall()
        if team_rows:
            key_org = team_rows[0]["organization_id"]
    if role == "org_admin" and key_org in (scope.get("admin_org_ids") or ()):
        return True
    return bool(key_team and key_team in (scope.get("admin_team_ids") or ()))


def _upper_bound_problem(op: dict, row: dict, now_unix: int) -> str | None:
    """轮换组合内旧密钥新到期的上界：不晚于原到期、不晚于当前+8760 小时（等号允许）。

    缺失或不可解析的新到期交既有表单、op 与网关校验拒绝；下限由共享纯函数与表单把关，这里不重复卡。
    """
    new_unix = _rfc3339_unix(op.get("expires_at"))
    if new_unix is None:
        return None
    old_raw = row.get("expires_at")
    if old_raw not in (None, ""):
        old_unix = _rfc3339_unix(old_raw)
        if old_unix is not None and new_unix > old_unix:
            return UPPER_ORIGINAL_DETAIL
    if new_unix > now_unix + GRACE_CAP_HOURS * 3600:
        return UPPER_GRACE_CAP_DETAIL
    return None


def _identity_not_ready(main):
    from server.system.change_routes import _identity_model_not_ready_problem

    return _identity_model_not_ready_problem(main)


def _out_of_scope(main):
    return main._forbidden("key.write", OUT_OF_SCOPE_MESSAGE, reason="out_of_scope")


def _change_document_rejected(detail: str):
    from fastapi.responses import JSONResponse

    return JSONResponse({"error": "change_document_rejected", "detail": detail, "exit_code": 2}, status_code=422)


def rotation_precheck(main, ctx: dict, ops: object, role: str | None):
    """轮换组合的只读前置（#209）：目标范围、25 状态口径与到期上界。

    在 `_check_ops_permission` 动作判定之后、`_scope_problem` 之前调用，计划与应用各执行一次；
    拒绝不写库、不签令牌、不调网关、不写审计。
    """
    if not isinstance(ops, list):
        return None
    targets = _rotation_targets(ops)
    if targets is None:
        return None
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return _identity_not_ready(main)
    from server.auth import bindings as bindings_module

    bound = role in bindings_module.BOUND_ROLES
    scope = bindings_module.scope_for_ctx(main, ctx) if bound else None
    try:
        conn = readonly_connect(path)
    except sqlite3.Error:
        return _identity_not_ready(main)
    try:
        status_maps = _load_key_status_maps(conn)
        if status_maps is None and bound:
            return _identity_not_ready(main)
        has_expiry_column = bool(_optional_columns(conn, "virtual_keys", ("expires_at",)))
        now_unix = int(datetime.now(timezone.utc).timestamp())
        for op in targets:
            key_id = str(op.get("id") or "").strip()
            if not key_id:
                return _out_of_scope(main)
            row = conn.execute("SELECT * FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
            if row is None:
                return _out_of_scope(main)
            row = dict(row)
            if bound and not _target_in_scope(conn, scope, str(role or ""), row):
                return _out_of_scope(main)
            if status_maps is None:
                # 平台超管在旧身份模型上跳过状态与到期上界，交既有网关迁移拒绝。
                continue
            if not has_expiry_column:
                # 缺到期列时跳过状态与到期上界，交既有计划门禁或网关缺列拒绝。
                continue
            status = _new_model_key_status(row, status_maps, now_unix)
            if status != "active":
                return _change_document_rejected(rotate_status_reason(status, row))
            detail = _upper_bound_problem(op, row, now_unix)
            if detail:
                return _change_document_rejected(detail)
        return None
    except sqlite3.Error:
        return _identity_not_ready(main)
    finally:
        conn.close()
