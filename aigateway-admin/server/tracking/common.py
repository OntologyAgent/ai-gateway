"""上游动态跟踪（M15 / V1.2 WP5A）：公共工具。"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

_WHITESPACE_RE = re.compile(r"\s+")
_EMAIL_TEXT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SENSITIVE_TEXT_RE = re.compile(
    r"(?i)((?:[A-Za-z0-9]+[_-])*(?:password|passwd|pwd|token|secret|api[_-]?key|apikey|authorization|cookie|session|credential)"
    r"[\"\'\s:=-]+)([A-Za-z0-9._~+/=-]{2,})"
)
_BEARER_TEXT_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{2,}")


def utc_now_iso(now: float | None = None) -> str:
    """UTC 秒级时间戳，与项目其它模块保持 YYYY-MM-DDTHH:MM:SSZ 格式。"""
    value = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def normalize_text(text: str) -> str:
    """逐行压缩空白并丢弃空行；保持行的先后顺序（表格逐行文本因此保留）。"""
    if not text:
        return ""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _WHITESPACE_RE.sub(" ", raw).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def truncate_text(text: str, limit: int) -> tuple[str, bool]:
    """按字符截断，返回（结果, 是否截断）；截断后总长不超过 limit。"""
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    suffix = "…"
    if limit <= len(suffix):
        return text[:limit], True
    return text[: limit - len(suffix)] + suffix, True


def bounded_json_bytes(value: Any, limit: int) -> tuple[bool, str | None]:
    """序列化 JSON 并检查字节上限；不可序列化或超限返回（False, 原因）。"""
    import json

    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        return False, f"不是合法 JSON：{type(exc).__name__}"
    if len(text.encode("utf-8")) > limit:
        return False, f"超过 {limit} 字节上限"
    return True, None


def redact_text(raw: Any, limit: int = 240) -> str:
    """脱敏文本：遮蔽邮箱、令牌与口令等敏感值，并按字符上限截断。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _EMAIL_TEXT_RE.sub("[已脱敏邮箱]", text)
    text = _BEARER_TEXT_RE.sub(lambda m: m.group(1) + "[已脱敏]", text)
    text = _SENSITIVE_TEXT_RE.sub(lambda m: m.group(1) + "[已脱敏]", text)
    result, _ = truncate_text(text, max(1, int(limit)))
    return result
