"""配置域写操作预填（组织/主体/字典/接入方/接入点/密钥/设置，从 chat_write 迁出）。"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from server.chat.prefills.common import (
    _admin,
    _ro,
)


def _org_row(org_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return None, "管理面没有接身份库"
    try:
        conn = _ro(path)
        try:
            cols = main._optional_columns(
                conn, "organizations", ("name", "cost_center", "contact_name", "contact_email", "models")
            )
            extra = "".join(", " + column for column in cols)
            row = conn.execute(
                "SELECT id, kind, enabled" + extra + " FROM organizations WHERE id = ?", (org_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "身份库读不了（%s）" % type(exc).__name__
    return (dict(row) if row else None), None


def _key_row(key_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return None, "管理面没有接身份库"
    try:
        conn = _ro(path)
        try:
            cols = main._optional_columns(conn, "virtual_keys", ("key_prefix", "expires_at"))
            extra = "".join(", " + column for column in cols)
            row = conn.execute(
                "SELECT id, enabled" + extra + " FROM virtual_keys WHERE id = ?", (key_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "身份库读不了（%s）" % type(exc).__name__
    return (dict(row) if row else None), None


def _key_rotate_snapshot(key_id: str) -> tuple[dict | None, dict | None, str | None]:
    """轮换预填：同一连接读旧密钥行与新身份模型映射；缺到期列或旧身份模型失败关闭。"""
    main = _admin()
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return None, None, "管理面没有接身份库"
    try:
        conn = _ro(path)
        try:
            cols = main._optional_columns(
                conn,
                "virtual_keys",
                (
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
                ),
            )
            extra = "".join(", " + column for column in cols)
            row = conn.execute(
                "SELECT id, enabled" + extra + " FROM virtual_keys WHERE id = ?", (key_id,)
            ).fetchone()
            status_maps = main._load_key_status_maps(conn)
            missing: list[str] = []
            if status_maps is None:
                from server.usage import routes as usage_routes

                missing = list(usage_routes._missing_identity_model(main, conn)) or ["organizations"]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, None, "身份库读不了（%s）" % type(exc).__name__
    if "expires_at" not in cols:
        return None, None, "密钥库没有到期列，不能轮换（先给 virtual_keys 补 expires_at 列并重启网关）"
    if row is None:
        return None, None, None
    if status_maps is None:
        return None, None, _identity_model_not_ready_error(missing)
    return dict(row), status_maps, None


def _key_rotate_row(key_id: str) -> tuple[dict | None, str | None]:
    row, _maps, err = _key_rotate_snapshot(key_id)
    return row, err


def _key_rotate_status_reason(status: str, row: dict) -> str:
    """非 active 密钥的拒绝原因：保留既有三类措辞，其余复用列表状态文案。"""
    if status == "revoked":
        return "这把密钥已停用或吊销，不能轮换"
    if status == "blocked":
        return "这把密钥已被临时封禁，解封后才能轮换"
    if status == "expired":
        return "这把密钥已经过期（%s），不能轮换" % str(row.get("expires_at") or "")
    from server.chat.tools import STATUS_TEXT

    return "这把密钥当前状态为「%s」，不能轮换" % STATUS_TEXT.get(status, status)


def _past_iso(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    return parsed <= datetime.now(timezone.utc)


def _registry_row(table: str, row_id: str, columns: tuple[str, ...], wanted: tuple[str, ...]) -> tuple[dict | None, str | None]:
    main = _admin()
    path = main.REGISTRY_DB or ""
    if not path or not Path(path).exists():
        return None, "管理面没有接登记库"
    try:
        conn = _ro(path)
        try:
            optional = main._optional_columns(conn, table, wanted)
            extra = "".join(", " + column for column in optional)
            row = conn.execute(
                "SELECT " + ", ".join(columns) + extra + " FROM " + table + " WHERE id = ?", (row_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "登记库读不了（%s）" % type(exc).__name__
    if row is None:
        return None, None
    data = dict(row)
    main._decode_json_lists(data)
    return data, None


def derive_credential_ref(provider_id: str) -> str:
    """与新建向导 deriveCredentialRef 同一规则：只是迁移来源备注，网关仍校验它的形状。"""
    base = re.sub(r"[^A-Z0-9]+", "_", provider_id.upper())
    return (base if base[:1].isalpha() else "KEY_" + base) + "_API_KEY"


DICTIONARY_KINDS = ("application", "tool")


DICTIONARY_KIND_TEXT = {"application": "应用", "tool": "工具"}


DICTIONARY_COLUMNS = ("kind", "id", "tenant_id", "name", "enabled")


def _dictionary_row(kind: str, item_id: str) -> tuple[dict | None, str | None]:
    """只读归属字典条目现状（M1.4）。"""
    main = _admin()
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return None, "管理面没有接身份库"
    if kind not in DICTIONARY_KINDS:
        return None, "字典类型非法：" + str(kind) + "（只能是 application / tool）"
    try:
        conn = _ro(path)
        try:
            present = main._optional_columns(conn, "dictionary_entries", DICTIONARY_COLUMNS)
            if len(present) < len(DICTIONARY_COLUMNS):
                return None, "身份库还没有归属字典表（dictionary_entries），先运行 admin migrate --keys <path> 补齐"
            row = conn.execute(
                "SELECT kind, id, name, enabled FROM dictionary_entries WHERE kind = ? AND id = ?",
                (kind, item_id),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "身份库读不了（%s）" % type(exc).__name__
    return (dict(row) if row else None), None


def prefill_dictionary_upsert(args: dict) -> tuple[dict | None, str | None]:
    kind = str(args.get("kind") or "application").strip() or "application"
    if kind not in DICTIONARY_KINDS:
        return None, "字典类型非法：" + kind + "（只能是 application / tool）"
    item_id = str(args.get("id") or "").strip()
    if not item_id:
        return None, "要给归属字典条目编号"
    row, err = _dictionary_row(kind, item_id)
    if err:
        return None, err
    if row:
        return {
            "kind": row.get("kind") or kind,
            "id": row.get("id") or item_id,
            "name": row.get("name") or "",
            "enabled": bool(row.get("enabled")),
        }, None
    return {
        "kind": kind,
        "id": item_id,
        "name": str(args.get("name") or "").strip(),
        "enabled": True,
    }, None


def prefill_dictionary_disable(args: dict) -> tuple[dict | None, str | None]:
    kind = str(args.get("kind") or "").strip()
    if not kind:
        return None, "要给字典类型（application / tool）"
    if kind not in DICTIONARY_KINDS:
        return None, "字典类型非法：" + kind + "（只能是 application / tool）"
    item_id = str(args.get("id") or "").strip()
    if not item_id:
        return None, "要给归属字典条目编号"
    row, err = _dictionary_row(kind, item_id)
    if err:
        return None, err
    if not row:
        return None, "没有这个归属字典条目：" + kind + "/" + item_id
    if not row.get("enabled"):
        return None, "归属字典条目已经停用，不需要重复停用：" + kind + "/" + item_id
    return {
        "kind": kind,
        "id": item_id,
        "name": row.get("name") or "",
        "enabled": bool(row.get("enabled")),
    }, None


def _org_has_cost_center_column() -> tuple[bool, str | None]:
    """身份库 organizations 表有没有 cost_center 列；旧库缺列时预填不伪造该键。"""
    main = _admin()
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return False, "管理面没有接身份库"
    try:
        conn = _ro(path)
        try:
            present = main._optional_columns(conn, "organizations", ("cost_center",))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, "身份库读不了（%s）" % type(exc).__name__
    return ("cost_center" in present), None


def prefill_org_upsert(args: dict) -> tuple[dict | None, str | None]:
    org_id = str(args.get("id") or "").strip()
    if not org_id:
        return None, "要给组织编号"
    row, err = _org_row(org_id)
    if err:
        return None, err
    from server.chat.prefills.identity_prefills import _models_text, _table_has_column

    supported, err = _table_has_column("organizations", "models")
    if err:
        return None, err
    if row:
        if "cost_center" in row:
            row["cost_center"] = row.get("cost_center") or ""
        row["models"] = _models_text(row.get("models"))
        row["models_supported"] = "1" if supported else "0"
        return row, None
    has_cost_center, err = _org_has_cost_center_column()
    if err:
        return None, err
    values: dict = {
        "id": org_id,
        "kind": "internal",
        "enabled": True,
        "name": "",
        "models": _models_text(args.get("models")),
        "models_supported": "1" if supported else "0",
    }
    if has_cost_center:
        values["cost_center"] = ""
    return values, None


def prefill_org_disable(args: dict) -> tuple[dict | None, str | None]:
    org_id = str(args.get("id") or "").strip()
    if not org_id:
        return None, "要给组织编号"
    row, err = _org_row(org_id)
    if err:
        return None, err
    if not row:
        return None, "没有这个组织：" + org_id
    return row, None


def prefill_provider_upsert(args: dict) -> tuple[dict | None, str | None]:
    """M12.9 / M12.10：id 可空（空 id 也能出空表单）；credential_ref 自动生成，不再手填。"""
    provider_id = str(args.get("id") or "").strip()
    row = None
    if provider_id:
        row, err = _registry_row(
            "providers",
            provider_id,
            ("id", "name", "credential_ref", "enabled"),
            ("logo", "logo_color", "type", "website", "api_key_url", "sort_order"),
        )
        if err:
            return None, err
        if row:
            return row, None
    return {
        "id": provider_id,
        "name": str(args.get("name") or "").strip(),
        "credential_ref": derive_credential_ref(provider_id) if provider_id else "",
        "enabled": True,
        "logo": "",
        "logo_color": "",
        "type": "custom",
        "website": "",
        "api_key_url": "",
        "sort_order": "",
    }, None


def prefill_provider_set_secret(args: dict) -> tuple[dict | None, str | None]:
    provider_id = str(args.get("id") or "").strip()
    if not provider_id:
        return None, "要给接入方编号"
    row, err = _registry_row(
        "providers", provider_id, ("id", "name", "enabled"), ("credential_hint", "credential_fingerprint")
    )
    if err:
        return None, err
    if not row:
        return None, "没有这个接入方：" + provider_id
    return {
        "id": provider_id,
        "name": row.get("name") or "",
        "credential_hint": row.get("credential_hint") or "",
        "credential_fingerprint": row.get("credential_fingerprint") or "",
        "secret": "",
    }, None


def prefill_provider_disable(args: dict) -> tuple[dict | None, str | None]:
    provider_id = str(args.get("id") or "").strip()
    if not provider_id:
        return None, "要给接入方编号"
    row, err = _registry_row("providers", provider_id, ("id", "name", "enabled"), ())
    if err:
        return None, err
    if not row:
        return None, "没有这个接入方：" + provider_id
    return row, None


def prefill_endpoint_upsert(args: dict) -> tuple[dict | None, str | None]:
    endpoint_id = str(args.get("id") or "").strip()
    if not endpoint_id:
        return None, "要给接入点编号"
    row, err = _registry_row(
        "endpoints",
        endpoint_id,
        (
            "id",
            "provider_id",
            "model_name",
            "native_format",
            "upstream_model",
            "base_url",
            "model_kind",
            "priority",
            "enabled",
        ),
        ("model_version", "context_window", "max_output_tokens", "input_modalities", "effort_levels", "effort_default"),
    )
    if err:
        return None, err
    if row:
        # 已登记「这个模型不提供档位」（effort_levels=[]）时，表单里显示为空文本；
        # 用隐藏默认值告诉对话提交侧「空文本不是没登记，要照旧写回 []」。
        levels = row.get("effort_levels")
        row["effort_levels_empty"] = "1" if isinstance(levels, list) and len(levels) == 0 else ""
        return row, None
    return {
        "id": endpoint_id,
        "provider_id": str(args.get("provider_id") or "").strip(),
        "model_name": str(args.get("model_name") or "").strip(),
        "native_format": "anthropic_messages",
        "upstream_model": str(args.get("upstream_model") or "").strip(),
        "base_url": str(args.get("base_url") or "").strip(),
        "model_kind": "chat",
        "priority": str(args.get("priority") or "100"),
        "enabled": True,
        "model_version": "",
        "context_window": "",
        "max_output_tokens": "",
        "input_modalities": "",
        "effort_levels": "",
        "effort_default": "",
    }, None


def prefill_endpoint_disable(args: dict) -> tuple[dict | None, str | None]:
    endpoint_id = str(args.get("id") or "").strip()
    if not endpoint_id:
        return None, "要给接入点编号"
    row, err = _registry_row("endpoints", endpoint_id, ("id", "provider_id", "model_name", "priority", "enabled"), ())
    if err:
        return None, err
    if not row:
        return None, "没有这个接入点：" + endpoint_id
    return row, None


def _identity_model_missing() -> tuple[list[str] | None, str | None]:
    """新身份模型就绪检查：返回 (缺失项, 错误)；就绪时为 (None, None)。"""
    main = _admin()
    path = main.KEYS_DB or ""
    if not path or not Path(path).exists():
        return None, "管理面没有接身份库"
    from server.usage import routes as usage_routes

    try:
        conn = _ro(path)
        try:
            missing = list(usage_routes._missing_identity_model(main, conn))
            if not missing and main._load_key_status_maps(conn) is None:
                missing = ["organizations"]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "身份库读不了（%s）" % type(exc).__name__
    return (missing or None), None


def _identity_model_not_ready_error(missing: list[str]) -> str:
    return "身份库缺少新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐"


def prefill_key_create(args: dict) -> tuple[dict | None, str | None]:
    user_id = str(args.get("user_id") or "").strip()
    team_id = str(args.get("team_id") or "").strip()
    agent_id = str(args.get("agent_id") or "").strip()
    if not (user_id or team_id or agent_id):
        return None, "要给 user_id / team_id / agent_id 之一（组织不是所有者；旧主体兼容路径已退场）"
    missing, err = _identity_model_missing()
    if err:
        return None, err
    if missing:
        return None, _identity_model_not_ready_error(missing)
    return {
        "user_id": user_id,
        "team_id": team_id,
        "organization_id": str(args.get("organization_id") or "").strip(),
        "agent_id": agent_id,
        "service_account": "1" if args.get("service_account") in (True, "1", "true", "on") else "0",
        "id": str(args.get("id") or ""),
        "project_id": str(args.get("project_id") or ""),
        "application_id": str(args.get("application_id") or ""),
        "tool_id": str(args.get("tool_id") or ""),
        "note": str(args.get("note") or ""),
        "expires_at": str(args.get("expires_at") or ""),
    }, None

def prefill_key_revoke(args: dict) -> tuple[dict | None, str | None]:
    key_id = str(args.get("id") or "").strip()
    if not key_id:
        return None, "要给密钥编号"
    row, err = _key_row(key_id)
    if err:
        return None, err
    if not row:
        return None, "没有这把密钥：" + key_id
    return row, None


def prefill_key_rotate(args: dict) -> tuple[dict | None, str | None]:
    """轮换密钥预填：旧密钥信息只读展示，真正落库由 AgentPanel 拼 key.create + key.set_expiry。"""
    key_id = str(args.get("id") or "").strip()
    if not key_id:
        return None, "要给密钥编号"
    row, status_maps, err = _key_rotate_snapshot(key_id)
    if err:
        return None, err
    if not row:
        return None, "没有这把密钥：" + key_id
    if status_maps is None:
        return None, "身份库缺少新身份模型表，先运行 admin migrate --keys <path> 补齐"
    status = _admin()._new_model_key_status(
        row, status_maps, int(datetime.now(timezone.utc).timestamp())
    )
    if status != "active":
        return None, _key_rotate_status_reason(status, row)
    expires_at = str(row.get("expires_at") or "")
    raw_grace = args.get("grace_hours")
    if raw_grace in (None, ""):
        raw_grace = 72
    try:
        grace = float(raw_grace)
    except (TypeError, ValueError):
        return None, "旧密钥宽限期（小时）要是数字"
    if not (0 < grace <= 8760):
        return None, "旧密钥宽限期（小时）要在 0 到 8760 之间"
    note = str(args.get("note") if args.get("note") is not None else ("轮换自 " + key_id))
    if len(note) > 256:
        return None, "新密钥备注最长 256 个字"
    project_id = args.get("project_id")
    if project_id is None:
        project_id = row.get("project_id") or row.get("default_project_id") or ""
    application_id = args.get("application_id")
    if application_id is None:
        application_id = row.get("default_application_id") or ""
    tool_id = args.get("tool_id")
    if tool_id is None:
        tool_id = row.get("default_tool_id") or ""
    new_expires = args.get("new_expires_at") or args.get("expires_at") or ""
    prefix = str(row.get("key_prefix") or "")
    target = (prefix + "…" if prefix else key_id) + "（" + key_id + "）" if prefix else key_id
    return {
        "target": target,
        "expires_at": expires_at or "永不过期",
        "grace_hours": str(int(grace) if float(grace).is_integer() else grace),
        "project_id": str(project_id or ""),
        "application_id": str(application_id or ""),
        "tool_id": str(tool_id or ""),
        "note": note,
        "new_expires_at": str(new_expires),
        "id": key_id,
        "user_id": str(row.get("user_id") or ""),
        "team_id": str(row.get("team_id") or ""),
        "organization_id": str(row.get("organization_id") or ""),
        "agent_id": str(row.get("agent_id") or ""),
        "service_account": "1" if row.get("is_service_account") else "0",
        "old_expires_at": expires_at,
    }, None


def prefill_tracking_run(args: dict) -> tuple[dict | None, str | None]:
    """手动运行上层动态跟踪：provider_id / source_id 均可不填，留空即全量运行。"""
    provider_id = str(args.get("provider_id") or "").strip()
    source_id = str(args.get("source_id") or "").strip()
    if not provider_id and not source_id:
        scope_text = "全量运行所有跟踪中的接入方与已启用数据源"
    elif provider_id and not source_id:
        scope_text = "仅运行接入方 " + provider_id + " 的已启用数据源"
    elif provider_id and source_id:
        scope_text = "仅重试接入方 " + provider_id + " 的数据源 " + source_id
    else:
        scope_text = "需要同时填写接入方编号才能重试单个数据源"
    return {
        "provider_id": provider_id,
        "source_id": source_id,
        "scope": scope_text,
    }, None


def prefill_reload(args: dict) -> tuple[dict | None, str | None]:
    return {
        "scope": "重新读取登记库并原子替换内存快照；失败保留旧快照；成功或失败都会记一行重载审计",
    }, None


def prefill_usage_rebuild(args: dict) -> tuple[dict | None, str | None]:
    """重试重建用量日汇总的只读预填：当前配置、已生成偏移、待重建与重建进行中状态。"""
    main = _admin()
    try:
        offset = main.reporting_offset_minutes(main.REGISTRY_DB)
        current = main.normalize_offset(offset)
        label = main.offset_label(offset)
        usage_ready = bool(main.USAGE_DB and Path(main.USAGE_DB).exists())
        stored = main.stored_day_offset(main.USAGE_DB) if usage_ready else None
        stored_value = stored if stored is not None else 0
        rebuild_required = bool(usage_ready and stored_value != offset)
        from server.system import usage_rebuild

        rebuilding = usage_rebuild.is_rebuilding()
    except Exception as exc:
        return None, "统计时区读不了（%s）" % type(exc).__name__
    if not usage_ready:
        stored_text = "未接用量库"
    elif rebuild_required:
        stored_text = main.offset_label(stored_value) + "（与当前配置不一致，待重做日汇总）"
    else:
        stored_text = main.offset_label(stored_value) + "（与当前配置一致）"
    if rebuilding:
        stored_text += "（重建进行中）"
    return {
        "key": "usage.day_offset",
        "current": label + "（" + current + "）",
        "stored": stored_text,
        "rebuild_required": rebuild_required,
        "rebuilding": rebuilding,
        "scope": "先重载网关再按当前统计时区重建，不改时区",
    }, None


def prefill_setting_upsert(args: dict) -> tuple[dict | None, str | None]:
    main = _admin()
    key = str(args.get("key") or getattr(main, "DAY_OFFSET_KEY", "usage.day_offset") or "usage.day_offset").strip() or "usage.day_offset"
    if key != "usage.day_offset":
        return None, "目前只支持统计时区键 usage.day_offset"
    try:
        raw = main.registry_day_offset_raw(main.REGISTRY_DB)
        offset = main.reporting_offset_minutes(main.REGISTRY_DB)
        current = main.normalize_offset(offset)
        label = main.offset_label(offset)
        usage_ready = bool(main.USAGE_DB and Path(main.USAGE_DB).exists())
        stored = main.stored_day_offset(main.USAGE_DB) if usage_ready else None
        stored_value = stored if stored is not None else 0
        rebuild = bool(usage_ready and stored_value != offset)
        stored_text = (
            "未接用量库"
            if not usage_ready
            else main.offset_label(stored_value) + ("（与配置不一致，保存后会自动重载并重建日汇总）" if rebuild else "（已按当前统计时区生成）")
        )
    except Exception as exc:
        return None, "统计时区读不了（%s）" % type(exc).__name__
    value_arg = str(args.get("value") or "").strip()
    return {
        "key": "usage.day_offset",
        "current": label + "（" + current + "）",
        "stored": stored_text,
        "value": value_arg or current,
        "raw": raw or "",
    }, None


def prefill_routing_policy_update(args: dict) -> tuple[dict | None, str | None]:
    """路由策略预填：与 GET /api/routing-policy 读同一只读视图。"""
    main = _admin()
    from server.system.catalog_governance import read_registry_settings

    settings = read_registry_settings(main.REGISTRY_DB)
    routing = settings.get("routing") or {}
    timing = settings.get("timing") or {}
    circuit = settings.get("circuit") or {}
    order = routing.get("candidate_order") or []
    return {
        "failover_enabled": "true" if routing.get("failover_enabled") else "false",
        "allow_cross_provider": "true" if routing.get("allow_cross_provider") else "false",
        "candidate_order": ", ".join(str(item) for item in order) if isinstance(order, (list, tuple)) else str(order),
        "connect_timeout_ms": str(timing.get("connect_timeout_ms")),
        "headers_timeout_ms": str(timing.get("headers_timeout_ms")),
        "max_retries": str(timing.get("max_retries")),
        "failure_threshold": str(circuit.get("failure_threshold")),
        "open_cooldown_ms": str(circuit.get("open_cooldown_ms")),
        "half_open_successes": str(circuit.get("half_open_successes")),
        "half_open_permits": str(circuit.get("half_open_permits")),
    }, None


def prefill_mcp_policy_update(args: dict) -> tuple[dict | None, str | None]:
    main = _admin()
    from server.core.mcp_policy import read_mcp_policy

    policy = read_mcp_policy(main.REGISTRY_DB)
    return {
        "allowed_origins": "\n".join(policy.get("allowed_origins") or []),
        "max_tool_rounds": str(policy.get("max_tool_rounds", 8)),
        "request_timeout_ms": str(policy.get("request_timeout_ms", 15000)),
        "max_retries": str(policy.get("max_retries", 1)),
        "failure_threshold": str(policy.get("failure_threshold", 5)),
        "open_cooldown_ms": str(policy.get("open_cooldown_ms", 30000)),
        "half_open_successes": str(policy.get("half_open_successes", 2)),
        "half_open_permits": str(policy.get("half_open_permits", 1)),
    }, None


def prefill_mcp_credential_set(args: dict) -> tuple[dict | None, str | None]:
    main = _admin()
    from server.core.mcp_policy import normalize_origin_entry, read_mcp_credential

    raw_origin = str(args.get("origin") or "").strip()
    normalized, err = normalize_origin_entry(raw_origin) if raw_origin else ("", None)
    if err:
        return None, "MCP 来源非法：" + err
    origin = normalized or ""
    meta = read_mcp_credential(main.REGISTRY_DB, origin) or {} if origin else {}
    return {
        "origin": origin,
        "hint": meta.get("hint") or "",
        "fingerprint": meta.get("fingerprint") or "",
        # 明文永不回填/回显：无论调用方传没传 secret，表单都从空开始。
        "secret": "",
    }, None


def prefill_mcp_credential_remove(args: dict) -> tuple[dict | None, str | None]:
    main = _admin()
    from server.core.mcp_policy import normalize_origin_entry, read_mcp_credential

    raw_origin = str(args.get("origin") or "").strip()
    normalized, err = normalize_origin_entry(raw_origin) if raw_origin else ("", None)
    if err:
        return None, "MCP 来源非法：" + err
    origin = normalized or ""
    meta = read_mcp_credential(main.REGISTRY_DB, origin) or {} if origin else {}
    return {
        "origin": origin,
        "hint": meta.get("hint") or "",
        "fingerprint": meta.get("fingerprint") or "",
    }, None
