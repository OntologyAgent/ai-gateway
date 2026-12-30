"""#352 MCP 桥接治理：策略默认值、形状校验、来源归一化与登记库只读查询。

与网关 `admin_apply` 的 `mcp.policy` 校验同口径：拒绝未知字段、非法来源条目与越界数值；
来源归一化为小写、去尾部点、IPv6 带方括号、默认端口 443 省略。
"""

from __future__ import annotations

import ipaddress
import json
import re
import sqlite3
from pathlib import Path

MCP_POLICY_KEY = "mcp.policy"

MCP_POLICY_DEFAULTS: dict = {
    "allowed_origins": [],
    "max_tool_rounds": 8,
    "request_timeout_ms": 15000,
    "max_retries": 1,
    "failure_threshold": 5,
    "open_cooldown_ms": 30000,
    "half_open_successes": 2,
    "half_open_permits": 1,
}

_FIELD_RANGES: dict[str, tuple[int, int]] = {
    "max_tool_rounds": (1, 64),
    "request_timeout_ms": (100, 120000),
    "max_retries": (0, 10),
    "failure_threshold": (1, 1000),
    "open_cooldown_ms": (0, 3600000),
    "half_open_successes": (1, 1000),
    "half_open_permits": (1, 1000),
}

_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def _parse_port(text: str) -> tuple[int | None, str | None]:
    if not text or not text.isdigit():
        return None, "端口必须是 1–65535 的整数"
    port = int(text)
    if not 1 <= port <= 65535:
        return None, "端口必须是 1–65535 的整数"
    return port, None


def _normalize_host(host: str) -> tuple[str | None, str | None]:
    lowered = host.rstrip(".").lower()
    if not lowered:
        return None, "主机不能为空"
    try:
        ipaddress.IPv4Address(lowered)
        return lowered, None
    except ValueError:
        pass
    if lowered and all(ch.isdigit() or ch == "." for ch in lowered):
        return None, "IPv4 地址不合法"
    if len(lowered) > 253:
        return None, "域名过长"
    for label in lowered.split("."):
        if len(label) > 63 or not _DOMAIN_LABEL_RE.match(label):
            return None, "域名不合法"
    return lowered, None


def normalize_origin_entry(raw: str) -> tuple[str | None, str | None]:
    """把来源条目归一化；非法返回 (None, 原因)。"""
    if not isinstance(raw, str):
        return None, "必须是字符串"
    text = raw.strip()
    if not text:
        return None, "不能为空"
    if (
        "://" in text
        or "/" in text
        or "@" in text
        or "*" in text
        or "?" in text
        or "#" in text
        or any(ch.isspace() or ord(ch) < 32 for ch in text)
    ):
        return None, "只允许 host 或 host:port"
    if text.startswith("["):
        rest = text[1:]
        end = rest.find("]")
        if end < 0:
            return None, "IPv6 主机缺少右方括号"
        inner = rest[:end]
        try:
            ip = ipaddress.IPv6Address(inner)
        except ValueError:
            return None, "IPv6 地址不合法"
        after = rest[end + 1 :]
        port: int | None = None
        if after:
            if not after.startswith(":"):
                return None, "主机后面只能接 :端口"
            port, err = _parse_port(after[1:])
            if err:
                return None, err
        host = "[%s]" % ip.compressed
    else:
        if "[" in text or "]" in text:
            return None, "方括号只能包 IPv6 主机"
        colons = text.count(":")
        if colons == 0:
            host_part, port_text = text, None
        elif colons == 1:
            host_part, port_text = text.split(":", 1)
        else:
            return None, "IPv6 主机要带方括号"
        host, err = _normalize_host(host_part)
        if err:
            return None, err
        port = None
        if port_text is not None:
            port, err = _parse_port(port_text)
            if err:
                return None, err
    if port is None or port == 443:
        return host, None
    return "%s:%d" % (host, port), None


def validate_policy_value(value, *, allow_json_text: bool = True) -> tuple[dict | None, list[str]]:
    """校验并归一化 `mcp.policy` 的值（JSON 文本或字典）。返回 (规范化策略, 错误列表)。"""
    errors: list[str] = []
    if isinstance(value, str):
        if not allow_json_text:
            return None, ["mcp.policy 必须是 JSON 对象"]
        try:
            parsed = json.loads(value)
        except ValueError:
            return None, ["mcp.policy 必须是合法 JSON 对象"]
    elif isinstance(value, dict):
        parsed = value
    else:
        return None, ["mcp.policy 必须是 JSON 对象"]
    if not isinstance(parsed, dict):
        return None, ["mcp.policy 必须是 JSON 对象"]
    for key in parsed:
        if key != "allowed_origins" and key not in _FIELD_RANGES:
            errors.append("mcp.policy 不认识的字段：%s" % (key,))
    normalized: dict = {key: (list(default) if isinstance(default, list) else default) for key, default in MCP_POLICY_DEFAULTS.items()}
    if "allowed_origins" in parsed:
        origins = parsed["allowed_origins"]
        if not isinstance(origins, list):
            errors.append("allowed_origins 必须是字符串数组")
        else:
            cleaned: list[str] = []
            for item in origins:
                if not isinstance(item, str):
                    errors.append("allowed_origins 的每一项都必须是字符串")
                    continue
                origin, err = normalize_origin_entry(item)
                if err:
                    errors.append("allowed_origins 非法条目 %s：%s" % (item, err))
                elif origin is not None:
                    cleaned.append(origin)
            normalized["allowed_origins"] = sorted(set(cleaned))
    for field, (low, high) in _FIELD_RANGES.items():
        if field not in parsed:
            continue
        item = parsed[field]
        if isinstance(item, bool) or not isinstance(item, int) or not low <= item <= high:
            errors.append("%s 必须是 %d–%d 的整数" % (field, low, high))
        else:
            normalized[field] = item
    if errors:
        return None, errors
    return normalized, []


def validate_credential_secret(secret) -> list[str]:
    if not isinstance(secret, str) or secret == "":
        return ["MCP 凭证密钥不能为空"]
    if len(secret.encode("utf-8")) > 4096:
        return ["MCP 凭证密钥最长 4096 字节"]
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in secret):
        return ["MCP 凭证密钥不能包含控制字符或换行"]
    return []


def _readonly(path: str | None) -> sqlite3.Connection | None:
    if not path or not Path(path).exists():
        return None
    conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def read_mcp_policy(registry_db: str | None) -> dict:
    """当前有效策略（缺省/非法时用默认值）。"""
    policy = {
        key: (list(value) if isinstance(value, list) else value)
        for key, value in MCP_POLICY_DEFAULTS.items()
    }
    conn = _readonly(registry_db)
    if conn is None:
        return policy
    try:
        if not _table_exists(conn, "settings"):
            return policy
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (MCP_POLICY_KEY,)
        ).fetchone()
        if row is None:
            return policy
        raw = str(row["value"])
        try:
            parsed = json.loads(raw)
        except ValueError:
            return policy
        if isinstance(parsed, dict):
            normalized, errors = validate_policy_value(parsed, allow_json_text=False)
            if not errors and normalized is not None:
                return normalized
            # 库里历史值不合法时仍尽量展示已知字段（缺省用默认值）。
            for key in MCP_POLICY_DEFAULTS:
                if key in parsed:
                    policy[key] = parsed[key]
    except sqlite3.Error:
        return policy
    finally:
        conn.close()
    return policy


def read_mcp_credentials(registry_db: str | None) -> list[dict]:
    """凭证元数据列表：只有来源、掩码、指纹、更新时间与是否已配置；永不含密文/明文。"""
    conn = _readonly(registry_db)
    if conn is None:
        return []
    try:
        if not _table_exists(conn, "mcp_credentials"):
            return []
        rows = conn.execute(
            "SELECT origin, fingerprint, hint, updated_at FROM mcp_credentials ORDER BY origin"
        ).fetchall()
        return [
            {
                "origin": str(row["origin"]),
                "hint": str(row["hint"]),
                "fingerprint": str(row["fingerprint"]),
                "updated_at": str(row["updated_at"]),
                "configured": True,
            }
            for row in rows
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def read_mcp_credential(registry_db: str | None, origin: str) -> dict | None:
    target = normalize_origin_entry(str(origin or ""))[0] if origin else None
    if not target:
        return None
    for item in read_mcp_credentials(registry_db):
        if item["origin"] == target:
            return item
    return None


def mcp_policy_payload(registry_db: str | None) -> dict:
    """读取接口与对话读工具共用的载荷：当前策略、默认值与凭证元数据。"""
    return {
        "policy": read_mcp_policy(registry_db),
        "defaults": {
            key: (list(value) if isinstance(value, list) else value)
            for key, value in MCP_POLICY_DEFAULTS.items()
        },
        "credentials": read_mcp_credentials(registry_db),
    }
