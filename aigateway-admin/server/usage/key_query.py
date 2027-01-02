"""密钥列表共享只读查询：页面 /api/keys 与对话 list_keys 共用同一份口径。

- 调用方必须显式传入 scope（由 scope_for_ctx 解析），不设缺省不受限分支；缺失或无效范围零可见数据。
- 归属分类顺序与页面 keyTypeOf 一致：服务账号 → Agent → 纯团队 → 团队成员 → 个人。
- 筛选组合按同时满足（AND）；编号空串视为未给、未知编号返回空结果；非法枚举抛 KeyListError。
- 只读身份库：库里只有哈希，这里不选择也不返回哈希列。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from server.core.key_status import KEY_STATUSES

KEY_TYPES = ("personal", "team_member", "team", "service_account", "agent")
KEY_TYPE_TEXT = {
    "personal": "个人",
    "team_member": "团队成员",
    "team": "团队",
    "service_account": "服务账号",
    "agent": "Agent",
    "unknown": "其它",
}

_IDENTITY_TABLES = {
    "users": ("id", "tenant_id", "kind", "login_name", "display_name", "enabled", "status"),
    "organization_memberships": ("user_id", "organization_id", "user_role", "enabled"),
    "teams": ("id", "tenant_id", "organization_id", "name", "team_alias", "description", "enabled"),
    "team_memberships": ("team_id", "user_id", "role", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "project_alias", "name", "description", "enabled"),
    "agents": ("id", "tenant_id", "name", "enabled", "kill_switch"),
    "organizations": ("id", "tenant_id", "kind", "enabled"),
}
# #250：tenant_id 是租户一致判定的必需列，纳入就绪检查避免缺列时变成裸 SQL 错误。
_KEY_OWNERSHIP_COLUMNS = (
    "tenant_id", "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
)
# #98：默认归属三列老库可能没有，按可选列读；缺列以 NULL 返回，不拦读取。
_DEFAULT_ATTRIBUTION_COLUMNS = ("default_project_id", "default_application_id", "default_tool_id")
# #551：organizations.name 与 users.name 同属可选列；缺列时分别省略 org_name 键与回退用户展示名。
_USER_SUBJECT_NAME_SELECT = "COALESCE(u.display_name, u.name, u.login_name, u.id)"
_USER_SUBJECT_NAME_FALLBACK_SELECT = "COALESCE(u.display_name, u.login_name, u.id)"


def optional_key_select(main, conn) -> dict[str, str]:
    """密钥读取面（列表与详情共用）的可选列 SQL 片段：只探测 organizations.name 与 users.name。"""
    org_name = (
        ", o.name AS org_name"
        if "name" in main._optional_columns(conn, "organizations", ("name",))
        else ""
    )
    user_subject_name = (
        _USER_SUBJECT_NAME_SELECT
        if "name" in main._optional_columns(conn, "users", ("name",))
        else _USER_SUBJECT_NAME_FALLBACK_SELECT
    )
    return {"org_name": org_name, "user_subject_name": user_subject_name}


class KeyListError(Exception):
    """共享密钥查询的可读错误：code 给接口/工具分支，detail 给人看。"""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def key_type_of(row: dict) -> str:
    """密钥归属类型单一分类：顺序与页面 keyTypeOf 一致，服务账号优先；空串归属引用按「已填」。"""
    if bool(row.get("is_service_account")):
        return "service_account"
    if row.get("agent_id") is not None:
        return "agent"
    if row.get("team_id") is not None and row.get("user_id") is None:
        return "team"
    if row.get("user_id") is not None and row.get("team_id") is not None and row.get("agent_id") is None:
        return "team_member"
    if row.get("user_id") is not None and row.get("team_id") is None and row.get("agent_id") is None:
        return "personal"
    return "unknown"


def status_optional_select(main, conn, alias: str = "k") -> str:
    """状态推导用的可选列（blocked / expires_at）按内部别名拼进 SELECT；老库缺列时不选。"""
    columns = main._optional_columns(conn, "virtual_keys", ("blocked", "expires_at"))
    return "".join(f", {alias}.{column} AS _{column}" for column in columns)


def attach_key_status(main, row: dict, status_maps: dict, now_unix: int) -> None:
    """就地写回 row["status"]，并弹出内部别名（_tenant_id / _user_id / _blocked / _expires_at）不进入响应。"""
    data = dict(row)
    for alias, name in (
        ("_tenant_id", "tenant_id"),
        ("_user_id", "user_id"),
        ("_blocked", "blocked"),
        ("_expires_at", "expires_at"),
    ):
        if alias in row:
            data[name] = row[alias]
            row.pop(alias)
            data.pop(alias, None)
    row["status"] = main._new_model_key_status(data, status_maps, now_unix)


def key_row_visible(main, scope, row) -> bool:
    """密钥对当前数据范围是否可见：绑定组织 + 项目范围；团队管理员额外可看本团队密钥。"""
    if not isinstance(scope, dict):
        return False
    if scope.get("unrestricted"):
        return True
    if not main.bindings_module.can_see_org(scope, row.get("organization_id") or row.get("org_id")):
        return False
    if row.get("team_id") and row.get("team_id") in (scope.get("admin_team_ids") or []):
        return True
    return main.bindings_module.can_see_project(
        scope, row.get("project_id") or row.get("default_project_id")
    )


def attribution_maps(conn) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """团队/项目到所属组织的映射，用于判断密钥行的团队/项目归属标识是否在当前可见范围。"""
    teams = {
        str(row["id"]): (str(row["organization_id"]) if row["organization_id"] else None)
        for row in conn.execute("SELECT id, organization_id FROM teams").fetchall()
    }
    projects = {
        str(row["id"]): (str(row["organization_id"]) if row["organization_id"] else None)
        for row in conn.execute(
            "SELECT p.id, t.organization_id AS organization_id "
            "FROM projects p LEFT JOIN teams t ON t.id = p.team_id"
        ).fetchall()
    }
    return teams, projects


def mask_key_attribution(
    main,
    scope,
    row: dict,
    teams: dict[str, str | None],
    projects: dict[str, str | None],
) -> None:
    """受限角色不展示可见范围外的团队/项目可识别标识（#143 AC-4）。

    密钥本身是否可见与计数不变，只把不可见团队/项目对应的归属标识清空；
    团队可见性与团队详情一致（can_see_org），项目可见性与项目列表/详情一致
    （can_see_project_display）；平台超管保持原始展示。
    """
    if not isinstance(scope, dict) or scope.get("unrestricted"):
        return
    bindings = main.bindings_module
    team_id = row.get("team_id")
    project_id = row.get("project_id")
    default_project_id = row.get("default_project_id")

    def _team_visible(value: str) -> bool:
        return value in teams and bindings.can_see_org(scope, teams.get(value))

    def _project_visible(value: str) -> bool:
        return value in projects and bindings.can_see_project_display(
            scope, value, projects.get(value)
        )

    hidden_team = bool(team_id) and not _team_visible(str(team_id))
    hidden_project = bool(project_id) and not _project_visible(str(project_id))
    hidden_default_project = bool(default_project_id) and not _project_visible(
        str(default_project_id)
    )
    if hidden_team:
        row["team_id"] = None
        if (
            not row.get("user_id")
            and not row.get("agent_id")
            and str(row.get("subject_id") or "") == str(team_id)
        ):
            row["subject_id"] = ""
        if "subject_name" in row and row.get("subject_kind") == "team":
            row["subject_name"] = None
    if hidden_project:
        row["project_id"] = None
    if hidden_default_project and "default_project_id" in row:
        row["default_project_id"] = None


def missing_identity_model(main, conn) -> list[str]:
    missing: list[str] = []
    for table, columns in _IDENTITY_TABLES.items():
        present = set(main._optional_columns(conn, table, columns))
        if not set(columns).issubset(present):
            missing.append(table)
    key_cols = set(main._optional_columns(conn, "virtual_keys", _KEY_OWNERSHIP_COLUMNS))
    if not set(_KEY_OWNERSHIP_COLUMNS).issubset(key_cols):
        missing.append("virtual_keys(新归属列)")
    return missing


def _normalize_allowed_models(value):
    """密钥可用模型列是 JSON 数组文本：读接口统一还原成数组（NULL / 坏值当作不限）。"""
    if value is None or isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def normalize_filters(params: dict | None) -> dict:
    """校验并归一筛选参数；非法枚举直接拒绝，不静默当成空列表。"""
    params = params if isinstance(params, dict) else {}
    key_type = None
    raw_type = params.get("type")
    if raw_type not in (None, ""):
        key_type = str(raw_type)
        if key_type not in KEY_TYPES:
            raise KeyListError(
                "invalid_parameters",
                "type 只能是 personal / team_member / team / service_account / agent",
            )
    sa_filter = None
    raw_sa = params.get("service_account")
    if raw_sa not in (None, ""):
        lowered = str(raw_sa).strip().lower()
        if lowered in ("true", "1"):
            sa_filter = True
        elif lowered in ("false", "0"):
            sa_filter = False
        else:
            raise KeyListError("invalid_parameters", "service_account 只能是 true / false")

    def _text(name: str) -> str | None:
        value = params.get(name)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    return {
        "type": key_type,
        "user": _text("user"),
        "team": _text("team"),
        "org": _text("org"),
        "project": _text("project"),
        "agent": _text("agent"),
        "service_account": sa_filter,
    }


def normalize_status(value) -> str | None:
    """校验对话 status 筛选：只接受共享状态常量里的值。"""
    if value in (None, ""):
        return None
    status = str(value).strip()
    if status not in KEY_STATUSES:
        raise KeyListError("invalid_parameters", "status 只能是 " + " / ".join(KEY_STATUSES))
    return status


def _key_matches(row: dict, filters: dict) -> bool:
    if filters["user"] and row.get("user_id") != filters["user"]:
        return False
    if filters["team"] and row.get("team_id") != filters["team"]:
        return False
    if filters["org"] and (row.get("organization_id") or row.get("org_id")) != filters["org"]:
        return False
    if filters["project"] and (row.get("project_id") or row.get("default_project_id")) != filters["project"]:
        return False
    if filters["agent"] and row.get("agent_id") != filters["agent"]:
        return False
    if filters["service_account"] is not None and (
        bool(row.get("is_service_account", False)) != filters["service_account"]
    ):
        return False
    if filters["type"] and key_type_of(row) != filters["type"]:
        return False
    return True


def query_keys(main, scope, params: dict | None = None, *, now: datetime | None = None) -> dict:
    """共享只读密钥查找。scope 必须显式传入；缺失/无效范围由 key_row_visible 失败关闭为零行。"""
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        raise KeyListError("keys_store_not_configured", "管理面没有接身份库")
    filters = normalize_filters(params)
    status_filter = normalize_status((params or {}).get("status")) if isinstance(params, dict) else None
    sql = """
        SELECT k.id, k.enabled, k.tenant_id AS _tenant_id,
               COALESCE(k.user_id, k.agent_id, k.team_id, '') AS subject_id,
               CASE WHEN k.user_id IS NOT NULL THEN 'person'
                    WHEN k.agent_id IS NOT NULL THEN 'agent' ELSE 'team' END AS subject_kind,
               CASE WHEN k.user_id IS NOT NULL THEN u.enabled
                    WHEN k.agent_id IS NOT NULL THEN a.enabled
                    ELSE t.enabled END AS subject_enabled,
               COALESCE(k.organization_id, t.organization_id) AS org_id,
               o.kind AS org_kind, o.enabled AS org_enabled{org_name},
               CASE WHEN k.user_id IS NOT NULL THEN {user_subject_name}
                    WHEN k.agent_id IS NOT NULL THEN COALESCE(a.name, a.id)
                    ELSE COALESCE(t.name, t.team_alias, t.id) END AS subject_name{key_columns}
        FROM virtual_keys k
        LEFT JOIN users u ON u.id = k.user_id
        LEFT JOIN teams t ON t.id = k.team_id
        LEFT JOIN agents a ON a.id = k.agent_id
        LEFT JOIN organizations o ON o.id = COALESCE(k.organization_id, t.organization_id)
        ORDER BY k.id
    """
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            missing = missing_identity_model(main, conn)
            if missing:
                raise KeyListError(
                    "identity_model_not_ready",
                    "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐",
                )
            key_columns_present = main._optional_columns(
                conn, "virtual_keys", main._KEY_OPTIONAL_COLUMNS + _DEFAULT_ATTRIBUTION_COLUMNS
            )
            key_columns = main._select_columns("k", key_columns_present)
            selectors = optional_key_select(main, conn)
            rows = [
                dict(r)
                for r in conn.execute(
                    sql.format(key_columns=key_columns, **selectors)
                ).fetchall()
            ]
            status_maps = main._load_key_status_maps(conn)
            if status_maps is None:
                raise KeyListError(
                    "identity_model_not_ready",
                    "身份库缺少新身份模型表，先运行 admin migrate --keys <path> 补齐",
                )
            teams, projects = attribution_maps(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise KeyListError("keys_unreadable", str(exc)) from exc

    for r in rows:
        for column in _DEFAULT_ATTRIBUTION_COLUMNS:
            r.setdefault(column, None)
        if "is_service_account" in r:
            r["is_service_account"] = bool(r["is_service_account"])
    rows = [r for r in rows if key_row_visible(main, scope, r)]
    now = now or datetime.now(timezone.utc)
    for r in rows:
        if "allowed_models" in r:
            r["allowed_models"] = _normalize_allowed_models(r["allowed_models"])
        if "blocked" in r:
            r["blocked"] = bool(r["blocked"])
        r["enabled"] = bool(r["enabled"])
        r["subject_enabled"] = None if r["subject_enabled"] is None else bool(r["subject_enabled"])
        r["org_enabled"] = None if r["org_enabled"] is None else bool(r["org_enabled"])
        attach_key_status(main, r, status_maps, int(now.timestamp()))
        # 先按可见范围脱敏归属标识，再做筛选匹配：受限角色不会凭范围外团队/项目编号命中已脱敏行
        mask_key_attribution(main, scope, r, teams, projects)
    rows = [r for r in rows if _key_matches(r, filters)]
    if status_filter:
        rows = [r for r in rows if r["status"] == status_filter]
    # 有创建时间的按新到旧排在前头；没有的（签发功能上线前就在库里的）按编号排在后面
    rows.sort(
        key=lambda r: (
            r.get("created_at") is None,
            -(main._rfc3339_unix(r["created_at"]) or 0) if r.get("created_at") else 0,
            r["id"],
        )
    )
    usage = main._key_usage([r["id"] for r in rows], now)
    if usage.get("available"):
        last_used = usage.pop("last_used")
        monthly = usage.pop("monthly")
        for r in rows:
            r["last_used_at"] = last_used.get(r["id"])
            month = monthly.get(r["id"])
            r["month_calls"] = (month or {}).get("calls") or 0
            r["month_tokens_in"] = (month or {}).get("tokens_in") or 0
            r["month_tokens_out"] = (month or {}).get("tokens_out") or 0
    return {"sampled_at": main._now_iso(), "keys": rows, "usage": usage}
