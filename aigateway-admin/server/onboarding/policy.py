"""入驻策略校验、域名与邮箱规范化、默认引用校验。

纯校验与归一化模块：不写库、不抛裸异常给路由。开启自助注册时必须通过
`validate_policy_for_enable`，跨管理库配置、身份库默认引用与模型目录校验，
任一读取失败按失败关闭处理。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from server.auth.store import AuthError, normalize_email

PUBLIC_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "yahoo.com", "yahoo.co.jp", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
    "protonmail.com", "gmx.com", "mail.com", "yandex.com", "yandex.ru", "qq.com", "foxmail.com",
    "163.com", "126.com", "yeah.net", "sina.com", "sina.cn", "sohu.com", "139.com", "189.cn",
})

ALLOWED_DEFAULT_GLOBAL_ROLES = frozenset({"internal_member"})
ALLOWED_DEFAULT_ORG_ROLES = frozenset({"org_admin", "org_member"})
ALLOWED_DEFAULT_TEAM_ROLES = frozenset({"user", "admin"})

_DOMAIN_LABEL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
_PUBLIC_DOMAIN_MESSAGE = "{domain} 是公共邮箱域名，开放自助注册可能允许任意外部人员注册。"


def _clean_id(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def normalize_domain(value: Any) -> str:
    """规范化单个邮箱域名：strip、小写、去尾部点；拒绝通配符与非 ASCII 域名。"""
    if not isinstance(value, str):
        raise ValueError("邮箱域名必须是字符串。")
    text = value.strip().lower().rstrip(".")
    if not text or len(text) > 253:
        raise ValueError("邮箱域名无效。")
    if "*" in text:
        raise ValueError("邮箱域名不支持通配符，请显式列出完整域名。")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in text):
        raise ValueError("邮箱域名不能包含空白或控制字符。")
    if not text.isascii():
        raise ValueError("国际化域名不受支持，请使用 ASCII 或 Punycode 域名。")
    if "@" in text or "/" in text or ":" in text:
        raise ValueError("邮箱域名无效。")
    labels = text.split(".")
    if len(labels) < 2:
        raise ValueError("邮箱域名无效。")
    for label in labels:
        if (
            not label
            or len(label) > 63
            or label[0] == "-"
            or label[-1] == "-"
            or any(ch not in _DOMAIN_LABEL_CHARS for ch in label)
        ):
            raise ValueError("邮箱域名无效。")
    return text


def normalize_domains(value: Any) -> list[str]:
    """规范化域名白名单数组：去重并保持首次出现顺序。"""
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise ValueError("邮箱域名白名单必须是数组。")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("邮箱域名必须是字符串。")
        domain = normalize_domain(item)
        if domain not in seen:
            seen.add(domain)
            result.append(domain)
    return result


def normalize_models(value: Any) -> list[str]:
    """规范化默认模型列表：去首尾空白、丢弃空项、去重并保持顺序。"""
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise ValueError("默认模型列表必须是数组。")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("默认模型必须是字符串。")
        model = item.strip()
        if not model:
            continue
        if model not in seen:
            seen.add(model)
            result.append(model)
    return result


def email_domain(email: Any) -> str:
    """提取规范化邮箱的域名部分；邮箱非法时抛 AuthError。"""
    normalized = normalize_email(email)
    return normalized.rsplit("@", 1)[1]


def domain_allowed(email: Any, allowed_domains: Any) -> bool:
    """白名单精确匹配：大小写不敏感、去尾部点，不支持通配符或子域继承。"""
    try:
        domain = email_domain(email)
        allowed = normalize_domains(allowed_domains)
    except (AuthError, ValueError):
        return False
    return domain in allowed


def public_domain_warnings(policy_or_domains: Any) -> list[str]:
    """返回显式加入白名单的公共邮箱域名风险提示；不阻止保存。"""
    raw = (
        policy_or_domains.get("allowed_email_domains", [])
        if isinstance(policy_or_domains, Mapping)
        else policy_or_domains
    )
    try:
        domains = normalize_domains(raw or [])
    except ValueError:
        return []
    return [
        _PUBLIC_DOMAIN_MESSAGE.format(domain=domain)
        for domain in domains
        if domain in PUBLIC_EMAIL_DOMAINS
    ]


def _resolve_setting(main: Any, explicit: str | None, attr: str) -> str | None:
    if explicit is not None:
        return explicit or None
    if main is not None:
        value = getattr(main, attr, None)
    else:
        try:
            from server import main as server_main

            value = getattr(server_main, attr, None)
        except Exception:  # noqa: BLE001 - 解析失败按未配置处理
            value = None
    return value if isinstance(value, str) and value else None


def _open_ro(path: str | None) -> sqlite3.Connection | None:
    if not path or not Path(path).exists():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except sqlite3.Error:
        if conn is not None:
            conn.close()
        return None


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _catalog_models(registry_db: str | None) -> tuple[set[str], bool]:
    """读取当前模型目录；返回 (模型集合, 是否可读)。不可读按失败关闭。"""
    conn = _open_ro(registry_db)
    if conn is None:
        return set(), False
    try:
        tables = _tables(conn)
    except sqlite3.Error:
        return set(), False
    finally:
        conn.close()
    if not ({"endpoints", "model_groups"} & tables):
        return set(), False
    try:
        from server.system.catalog_governance import read_model_groups

        groups = read_model_groups(registry_db)
    except Exception:  # noqa: BLE001 - 目录读取失败按失败关闭
        return set(), False
    ids = {
        str(group["id"])
        for group in groups
        if isinstance(group, Mapping) and isinstance(group.get("id"), str) and group["id"]
    }
    return ids, True


def _unreadable_reference_errors(
    errors: dict[str, str], *, project_id: str | None
) -> None:
    message = "身份库不可读，无法校验默认引用。"
    errors.setdefault("default_organization_id", message)
    errors.setdefault("default_team_id", message)
    if project_id:
        errors.setdefault("default_project_id", message)


def _validate_identity_refs(
    errors: dict[str, str],
    *,
    org_id: str,
    team_id: str,
    project_id: str | None,
    keys_db: str | None,
) -> None:
    conn = _open_ro(keys_db)
    if conn is None:
        _unreadable_reference_errors(errors, project_id=project_id)
        return
    try:
        tables = _tables(conn)
        required = {"organizations", "teams"}
        if project_id:
            required.add("projects")
        if not required.issubset(tables):
            _unreadable_reference_errors(errors, project_id=project_id)
            return
        org_row = conn.execute(
            "SELECT enabled FROM organizations WHERE id = ?", (org_id,)
        ).fetchone()
        if org_row is None:
            errors["default_organization_id"] = "默认组织不存在。"
        elif not bool(org_row["enabled"]):
            errors["default_organization_id"] = "默认组织已停用。"
        team_row = conn.execute(
            "SELECT organization_id, enabled FROM teams WHERE id = ?", (team_id,)
        ).fetchone()
        if team_row is None:
            errors["default_team_id"] = "默认团队不存在。"
        elif not bool(team_row["enabled"]):
            errors["default_team_id"] = "默认团队已停用。"
        elif str(team_row["organization_id"] or "") != org_id:
            errors["default_team_id"] = "默认团队必须属于默认组织。"
        if project_id:
            project_row = conn.execute(
                "SELECT team_id, enabled FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if project_row is None:
                errors["default_project_id"] = "默认项目不存在。"
            elif not bool(project_row["enabled"]):
                errors["default_project_id"] = "默认项目已停用。"
            elif str(project_row["team_id"] or "") != team_id:
                errors["default_project_id"] = "默认项目必须属于默认团队。"
    except sqlite3.Error:
        _unreadable_reference_errors(errors, project_id=project_id)
    finally:
        conn.close()


def validate_policy_for_enable(
    policy: Any,
    *,
    main: Any = None,
    keys_db: str | None = None,
    registry_db: str | None = None,
) -> dict[str, str]:
    """校验策略是否允许开启自助注册；返回字段级错误（空字典表示通过）。"""
    if not isinstance(policy, Mapping):
        return {"policy": "入驻策略无效。"}
    errors: dict[str, str] = {}
    if policy.get("default_account_kind", "internal") != "internal":
        errors["default_account_kind"] = "默认账号类型必须为 internal。"
    if policy.get("default_role", "internal_member") not in ALLOWED_DEFAULT_GLOBAL_ROLES:
        errors["default_role"] = "默认全局角色只能为 internal_member。"
    if policy.get("default_org_role", "org_member") not in ALLOWED_DEFAULT_ORG_ROLES:
        errors["default_org_role"] = "默认组织角色无效。"
    if policy.get("default_team_role", "user") not in ALLOWED_DEFAULT_TEAM_ROLES:
        errors["default_team_role"] = "默认团队角色无效。"

    try:
        normalize_domains(policy.get("allowed_email_domains", []))
    except ValueError as exc:
        errors["allowed_email_domains"] = str(exc) or "邮箱域名白名单无效。"

    models: list[str] | None
    try:
        models = normalize_models(policy.get("default_models", []))
    except ValueError:
        errors["default_models"] = "默认模型列表无效。"
        models = None
    if models is not None:
        if not models:
            errors["default_models"] = "默认模型列表不能为空。"
        else:
            catalog, readable = _catalog_models(
                _resolve_setting(main, registry_db, "REGISTRY_DB")
            )
            if not readable:
                errors["default_models"] = "模型目录不可读，无法校验默认模型。"
            elif any(model not in catalog for model in models):
                errors["default_models"] = "默认模型不存在于当前模型目录。"

    org_id = _clean_id(policy.get("default_organization_id"))
    team_id = _clean_id(policy.get("default_team_id"))
    if not org_id:
        errors["default_organization_id"] = "默认组织不能为空。"
    if not team_id:
        errors["default_team_id"] = "默认团队不能为空。"
    project_raw = policy.get("default_project_id")
    project_id: str | None = None
    if project_raw is None:
        project_id = None
    elif isinstance(project_raw, str):
        project_id = project_raw.strip() or None
    else:
        errors["default_project_id"] = "默认项目无效。"

    if org_id and team_id:
        _validate_identity_refs(
            errors,
            org_id=org_id,
            team_id=team_id,
            project_id=project_id,
            keys_db=_resolve_setting(main, keys_db, "KEYS_DB"),
        )
    return errors


def _decode_json_alias(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            raise ValueError("字段必须是 JSON 数组。")
    return value


def extract_policy(body: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """归一化请求体中的策略字段，返回 (待保存字段, 字段级错误)。"""
    if not isinstance(body, Mapping):
        return {}, {"body": "入驻策略请求体必须是 JSON 对象。"}
    data: dict[str, Any] = {}
    errors: dict[str, str] = {}

    if "self_registration_enabled" in body:
        value = body["self_registration_enabled"]
        if isinstance(value, bool):
            data["self_registration_enabled"] = value
        elif isinstance(value, int) and value in (0, 1):
            data["self_registration_enabled"] = bool(value)
        else:
            errors["self_registration_enabled"] = "启用开关无效。"

    if "default_account_kind" in body:
        if body["default_account_kind"] == "internal":
            data["default_account_kind"] = "internal"
        else:
            errors["default_account_kind"] = "默认账号类型必须为 internal。"

    role_fields = (
        ("default_role", ALLOWED_DEFAULT_GLOBAL_ROLES, "默认全局角色无效。"),
        ("default_org_role", ALLOWED_DEFAULT_ORG_ROLES, "默认组织角色无效。"),
        ("default_team_role", ALLOWED_DEFAULT_TEAM_ROLES, "默认团队角色无效。"),
    )
    for field, allowed, message in role_fields:
        if field not in body:
            continue
        value = body[field]
        if isinstance(value, str) and value in allowed:
            data[field] = value
        else:
            errors[field] = message

    for field in ("default_organization_id", "default_team_id"):
        if field not in body:
            continue
        value = body[field]
        if isinstance(value, str):
            data[field] = value.strip()
        else:
            errors[field] = "字段无效。"

    if "default_project_id" in body:
        value = body["default_project_id"]
        if value is None:
            data["default_project_id"] = None
        elif isinstance(value, str):
            data["default_project_id"] = value.strip() or None
        else:
            errors["default_project_id"] = "默认项目无效。"

    domain_key = (
        "allowed_email_domains" if "allowed_email_domains" in body
        else ("allowed_email_domains_json" if "allowed_email_domains_json" in body else None)
    )
    if domain_key is not None:
        value = body[domain_key]
        if domain_key.endswith("_json"):
            try:
                value = _decode_json_alias(value)
            except ValueError as exc:
                errors["allowed_email_domains"] = str(exc)
                value = None
        if value is not None or domain_key == "allowed_email_domains":
            try:
                data["allowed_email_domains"] = normalize_domains(value)
            except ValueError as exc:
                errors["allowed_email_domains"] = str(exc) or "邮箱域名白名单无效。"

    models_key = (
        "default_models" if "default_models" in body
        else ("default_models_json" if "default_models_json" in body else None)
    )
    if models_key is not None:
        value = body[models_key]
        if models_key.endswith("_json"):
            try:
                value = _decode_json_alias(value)
            except ValueError as exc:
                errors["default_models"] = str(exc)
                value = None
        if value is not None or models_key == "default_models":
            try:
                data["default_models"] = normalize_models(value)
            except ValueError as exc:
                errors["default_models"] = str(exc) or "默认模型列表无效。"

    return data, errors
