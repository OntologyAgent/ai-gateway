"""V1.2 配置治理与对话写操作预填：配额、模型组、密钥可用模型。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from server.chat.prefills.common import _admin, _ro
from server.chat.prefills.identity_prefills import _load_row


def _quota_amount_text(micros) -> str:
    """微单位金额 → 表单美元文本（与页面 quotaAmountInput 同规则：去尾零，最多 6 位小数）。"""
    if micros is None or micros == "":
        return ""
    try:
        value = int(micros)
    except (TypeError, ValueError):
        return str(micros)
    if value in (-1, 0) or value < 0:
        return str(value)
    whole, frac = divmod(value, 1_000_000)
    frac_text = ("%06d" % frac).rstrip("0")
    return f"{whole}.{frac_text}" if frac_text else str(whole)


def _existing_quota_policy(scope_kind: str, scope_id: str) -> tuple[dict | None, str | None]:
    if not scope_kind or not scope_id:
        return None, None
    main = _admin()
    path = main.REGISTRY_DB or ""
    if not path or not Path(path).exists():
        return None, None
    try:
        conn = _ro(path)
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quota_policies'"
            ).fetchone()
            if table is None:
                return None, None
            row = conn.execute(
                "SELECT * FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
                (scope_kind, scope_id),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, "登记库读不了（%s）" % type(exc).__name__
    return (dict(row) if row else None), None


def prefill_quota_upsert(args: dict) -> tuple[dict | None, str | None]:
    scope_kind = str(args.get("scope_kind") or "org")
    scope_id = str(args.get("scope_id") or "")
    existing, err = _existing_quota_policy(scope_kind, scope_id)
    if err:
        return None, err
    current = existing or {}

    def pick_text(key: str, value_key: str, fallback: str) -> str:
        if key in args and args.get(key) is not None:
            return str(args.get(key))
        value = current.get(value_key)
        return str(value) if value is not None else fallback

    if "max_amount" in args and args.get("max_amount") is not None:
        amount = str(args.get("max_amount"))
    elif existing is not None and "max_amount_micros" in current:
        amount = _quota_amount_text(current.get("max_amount_micros"))
    else:
        amount = ""
    values = {
        "scope_kind": scope_kind,
        "scope_id": scope_id,
        "period": str(args.get("period") or current.get("period") or "month"),
        "max_amount": amount,
        "max_tokens": pick_text("max_tokens", "max_tokens", ""),
        "max_requests": pick_text("max_requests", "max_requests", ""),
        "rpm": pick_text("rpm", "rpm", ""),
        "tpm": pick_text("tpm", "tpm", ""),
        "concurrency": pick_text("concurrency", "concurrency", ""),
        "limit_mode": str(args.get("limit_mode") or current.get("limit_mode") or "soft"),
        "overage_action": str(args.get("overage_action") or current.get("overage_action") or "alert"),
        "reason": str(args.get("reason") if args.get("reason") is not None else (current.get("reason") or "")),
    }
    return values, None


def prefill_quota_remove(args: dict) -> tuple[dict, str | None]:
    values = {
        "scope_kind": str(args.get("scope_kind") or "org"),
        "scope_id": str(args.get("scope_id") or ""),
    }
    return values, None


def _existing_model_group(group_id: str) -> tuple[dict | None, str | None]:
    """读登记库 model_groups 现状；表缺失/没接登记库返回空（不阻止出表单），读取出错显式报错。"""
    if not group_id:
        return None, None
    try:
        from server.system import catalog_governance
        from server.core.db import admin_handle as _admin

        main = _admin()
        groups = catalog_governance.read_model_groups(main.REGISTRY_DB)
    except Exception as exc:  # noqa: BLE001
        return None, "模型组读不了（%s）" % type(exc).__name__
    for group in groups:
        if isinstance(group, dict) and str(group.get("id") or "") == group_id:
            return group, None
    return None, None


def prefill_model_group_upsert(args: dict) -> tuple[dict | None, str | None]:
    """模型组是全量 upsert：没传的字段保留登记库现状，避免对话改一个属性时把其余字段清空。"""
    group_id = str(args.get("id") or "").strip()
    existing, err = _existing_model_group(group_id)
    if err:
        return None, err
    current = existing or {}

    def pick_text(key: str, fallback: str = "") -> str:
        if key in args and args.get(key) is not None:
            return str(args.get(key))
        value = current.get(key)
        return str(value) if value is not None else fallback

    def pick_number(key: str) -> str:
        if key in args and args.get(key) is not None:
            return str(args.get(key))
        value = current.get(key)
        return "" if value is None else str(value)

    if "published" in args and args.get("published") is not None:
        published = "1" if args.get("published") not in (False, "0", "false", 0) else "0"
    elif existing is not None:
        published = "1" if current.get("published", True) else "0"
    else:
        published = "1"
    visible_raw = args.get("visible_orgs") if "visible_orgs" in args and args.get("visible_orgs") is not None else current.get("visible_orgs")
    visible_orgs = (
        ", ".join(str(item) for item in visible_raw)
        if isinstance(visible_raw, (list, tuple))
        else str(visible_raw or "")
    )
    values = {
        "id": group_id,
        "display_name": pick_text("display_name", ""),
        "description": pick_text("description", ""),
        "published": published,
        "sort_strategy": pick_text("sort_strategy", "priority") or "priority",
        "sort_order": pick_number("sort_order"),
        "default_context_window": pick_number("default_context_window"),
        "default_max_output_tokens": pick_number("default_max_output_tokens"),
        "visibility_mode": pick_text("visibility_mode", "all") or "all",
        "visible_orgs": visible_orgs,
    }
    return values, None


def _allowed_models_text(raw) -> tuple[str | None, str | None]:
    """解析身份库 virtual_keys.allowed_models：NULL/空串回空，JSON 字符串数组拼成 `, ` 文本。"""
    if raw is None or raw == "":
        return "", None
    if isinstance(raw, (list, tuple)):
        if all(isinstance(item, str) for item in raw):
            return ", ".join(raw), None
        return None, "这把密钥的可用模型格式不对（要是字符串数组）"
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None, "这把密钥的可用模型格式不对（要是 JSON 字符串数组）"
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        return None, "这把密钥的可用模型格式不对（要是 JSON 字符串数组）"
    return ", ".join(parsed), None


def prefill_key_set_allowed_models(args: dict) -> tuple[dict | None, str | None]:
    """密钥可用模型是全量替换：没传 allowed_models 时回读身份库现状，查不到或读坏了都失败关闭。"""
    key_id = str(args.get("id") or "").strip()
    if not key_id:
        return None, "要给密钥编号"
    if "allowed_models" in args:
        raw = args.get("allowed_models")
        if isinstance(raw, (list, tuple)):
            allowed = ", ".join(str(item) for item in raw)
        else:
            allowed = str(raw or "")
        return {"id": key_id, "allowed_models": allowed}, None
    row, err = _load_row("virtual_keys", key_id, ("allowed_models",))
    if err:
        return None, err
    if not row:
        return None, "没有这把密钥：" + key_id
    if "allowed_models" not in row:
        return None, "身份库还没有密钥可用模型列，先运行 admin migrate --keys <path> 补齐"
    allowed, err = _allowed_models_text(row.get("allowed_models"))
    if err:
        return None, err
    return {"id": key_id, "allowed_models": allowed}, None
