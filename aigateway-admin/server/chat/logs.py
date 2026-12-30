"""对话每轮日志（M12.8）：脱敏、落库与按会话编号追查。

边界：只写管理库的 `chat_turn_logs`（结构由 `auth.py` 的 SCHEMA_VERSION=3 维护）；
不参与模型调用与权限判断；写日志失败只记告警，不影响对话响应。
密钥、密文明文、完整令牌与密码一律先在 `redact_value` 里替换成占位符再落库。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("agw.chat_logs")

MAX_FIELD_CHARS = 8000
SENSITIVE_KEYS = {
    "secret",
    "plaintext",
    "password",
    "password_hash",
    "token",
    "authorization",
    "key_hash",
    "credential_ciphertext",
    "api_key",
    "api-key",
    "cookie",
    "set-cookie",
    "agw_kek",
    "gateway_token",
    "gateway_admin_token",
    "deepseek_api_key",
}
TOKEN_PATTERNS = (
    re.compile(r"agw-[A-Za-z0-9_-]+-[0-9a-fA-F]{32,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[:=]\s*)\S+"),
    re.compile(r"\b[0-9a-fA-F]{64}\b"),
)


def redact_text(text: str) -> str:
    out = str(text)
    for pattern in TOKEN_PATTERNS:
        if pattern.groups:
            out = pattern.sub(r"\1[已脱敏]", out)
        else:
            out = pattern.sub("[已脱敏]", out)
    if len(out) > MAX_FIELD_CHARS:
        out = out[:MAX_FIELD_CHARS] + "…（已截断）"
    return out


def redact_value(value: Any) -> Any:
    """递归脱敏：敏感键整值替换；字符串里的密钥 / 令牌 / 64 位哈希替换占位符。"""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in SENSITIVE_KEYS:
                result[str(key)] = "[已脱敏]"
            else:
                result[str(key)] = redact_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def _connect(db_path: str | Path) -> sqlite3.Connection | None:
    if not db_path or not Path(db_path).exists():
        return None
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def record_turn(
    db_path: str | Path,
    *,
    conversation_id: str,
    account_id: str | None,
    role: str | None,
    user_message: str,
    answer: str,
    tool_calls: list[dict[str, Any]],
    diagnostics: list[str],
    model: str | None,
    status: str = "ok",
    error: str | None = None,
    now_iso: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int | None:
    """落一条对话日志；任何失败只记日志、返回 None，不抛给对话请求。"""
    ts = now_iso or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    safe_user = redact_text(user_message)
    safe_answer = redact_text(answer or "")
    safe_tools = _bounded_tool_calls(redact_value(tool_calls or []), MAX_FIELD_CHARS)
    safe_diagnostics = _bounded_diagnostics(redact_value(diagnostics or []), MAX_FIELD_CHARS)
    safe_error = redact_text(error) if error else None
    own = conn is None
    try:
        if conn is None:
            conn = _connect(db_path)
            if conn is None:
                return None
        cur = conn.execute(
            "INSERT INTO chat_turn_logs(ts, conversation_id, account_id, role, user_message, answer, "
            "tool_calls_json, diagnostics_json, model, status, error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                ts,
                conversation_id,
                account_id,
                role,
                safe_user,
                safe_answer,
                safe_tools,
                safe_diagnostics,
                model,
                status,
                safe_error,
            ),
        )
        if own:
            conn.commit()
        return cur.lastrowid
    except sqlite3.Error as exc:
        logger.warning("chat_turn_logs write failed: %s", type(exc).__name__)
        return None
    finally:
        if own and conn is not None:
            conn.close()


def _bounded_tool_calls(tool_calls: Any, limit: int) -> str:
    """把工具调用编成不超过 limit 的合法 JSON 数组；放不下的结果换成截断标记。"""
    items = tool_calls if isinstance(tool_calls, list) else []
    marker_reserve = 160
    budget = max(64, limit - marker_reserve)
    kept: list[Any] = []
    truncated = False
    for item in items:
        raw = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if len(raw) > budget:
            truncated = True
            if isinstance(item, dict):
                compact = dict(item)
                preview = raw[: max(0, budget - 200)]
                compact["result"] = {"truncated": True, "preview": preview}
                item = compact
            else:
                item = {"truncated": True, "preview": raw[: max(0, budget - 80)]}
        candidate = json.dumps(kept + [item], ensure_ascii=False, sort_keys=True)
        if len(candidate) <= budget:
            kept.append(item)
        else:
            truncated = True
            break
    else:
        if len(json.dumps(kept, ensure_ascii=False, sort_keys=True)) > budget:
            truncated = True
            kept = kept[:-1]
    if truncated or len(kept) < len(items):
        kept.append({"name": "__truncated__", "truncated": True, "kept": len(kept), "total": len(items)})
    text = json.dumps(kept, ensure_ascii=False, sort_keys=True)
    if len(text) > limit:
        # 极端情况下（例如单条本身仍超限）退化为只剩截断标记，保证 JSON 合法且不超限
        text = json.dumps(
            [{"name": "__truncated__", "truncated": True, "kept": 0, "total": len(items)}],
            ensure_ascii=False, sort_keys=True,
        )
    return text


def _bounded_diagnostics(diagnostics: Any, limit: int) -> str:
    """把诊断信息编成不超过 limit 的合法 JSON 字符串数组；超限时保留前几条并加截断提示。"""
    items = diagnostics if isinstance(diagnostics, list) else []
    budget = max(64, limit - 120)
    kept: list[str] = []
    used = 2
    for item in items:
        text = str(item)
        encoded = json.dumps(text, ensure_ascii=False, sort_keys=True)
        if used + len(encoded) + 1 > budget:
            break
        kept.append(text)
        used += len(encoded) + 1
    if len(kept) < len(items):
        kept.append("…（已截断，共 %d 条）" % len(items))
    text = json.dumps(kept, ensure_ascii=False, sort_keys=True)
    if len(text) > limit:
        text = json.dumps(["…（已截断，共 %d 条）" % len(items)], ensure_ascii=False, sort_keys=True)
    return text


def _row_to_turn(row: sqlite3.Row) -> dict[str, Any]:
    try:
        tool_calls = json.loads(row["tool_calls_json"] or "[]")
    except ValueError:
        tool_calls = []
    try:
        diagnostics = json.loads(row["diagnostics_json"] or "[]")
    except ValueError:
        diagnostics = []
    return {
        "id": row["id"],
        "ts": row["ts"],
        "conversation_id": row["conversation_id"],
        "account_id": row["account_id"],
        "role": row["role"],
        "user_message": row["user_message"],
        "answer": row["answer"],
        "tool_calls": tool_calls,
        "diagnostics": diagnostics,
        "model": row["model"],
        "status": row["status"],
        "error": row["error"],
    }


def list_turns(
    db_path: str | Path,
    *,
    conversation_id: str | None = None,
    account_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """按会话编号 / 账号查对话日志，旧到新返回；表不存在按空列表处理。"""
    safe_limit = max(1, min(int(limit), 200))
    conn = _connect(db_path)
    if conn is None:
        return []
    try:
        clauses: list[str] = []
        args: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id = ?")
            args.append(conversation_id)
        if account_id:
            clauses.append("account_id = ?")
            args.append(account_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            "SELECT * FROM chat_turn_logs" + where + " ORDER BY id DESC LIMIT ?",
            [*args, safe_limit],
        ).fetchall()
        return [_row_to_turn(row) for row in reversed(rows)]
    except sqlite3.Error as exc:
        logger.warning("chat_turn_logs read failed: %s", type(exc).__name__)
        return []
    finally:
        conn.close()


def conversation_history(
    db_path: str | Path,
    conversation_id: str,
    *,
    max_messages: int = 20,
    account_id: str | None = None,
) -> dict[str, Any]:
    """把某会话的日志还原成成对的历史消息，并回传截取前是否裁剪、最后一条轮次时间。"""
    turns = list_turns(db_path, conversation_id=conversation_id, account_id=account_id, limit=200)
    messages: list[dict[str, str]] = []
    for turn in turns:
        messages.append({"role": "user", "content": turn["user_message"]})
        if turn["answer"] or turn["status"] == "ok":
            messages.append({"role": "assistant", "content": turn["answer"]})
    limit = max(1, int(max_messages))
    return {
        "messages": messages[-limit:],
        "truncated": len(messages) > limit,
        "last_ts": turns[-1]["ts"] if turns else None,
    }


MAX_EXPORT_TURNS = 10000
TURN_STATUSES = ("ok", "error", "cancelled")


def _turn_filters(
    *,
    conversation_id: str | None = None,
    account_id: str | None = None,
    status: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
) -> tuple[str, list[Any]]:
    """把共用的筛选条件拼成参数化 WHERE 子句；空值不参与筛选。"""
    clauses: list[str] = []
    args: list[Any] = []
    if conversation_id:
        clauses.append("conversation_id = ?")
        args.append(conversation_id)
    if account_id:
        clauses.append("account_id = ?")
        args.append(account_id)
    if status:
        clauses.append("status = ?")
        args.append(status)
    if from_ts:
        clauses.append("ts >= ?")
        args.append(from_ts)
    if to_ts:
        clauses.append("ts <= ?")
        args.append(to_ts)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, args


def query_turns(
    db_path: str | Path,
    *,
    conversation_id: str | None = None,
    account_id: str | None = None,
    status: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """按筛选条件分页查轮次（ts, id 升序），同时返回命中总数；表不存在按空处理。"""
    conn = _connect(db_path)
    if conn is None:
        return [], 0
    try:
        where, args = _turn_filters(
            conversation_id=conversation_id,
            account_id=account_id,
            status=status,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        total = int(conn.execute("SELECT COUNT(*) FROM chat_turn_logs" + where, args).fetchone()[0])
        rows = conn.execute(
            "SELECT * FROM chat_turn_logs" + where + " ORDER BY ts ASC, id ASC LIMIT ? OFFSET ?",
            [*args, int(limit), int(offset)],
        ).fetchall()
        return [_row_to_turn(row) for row in rows], total
    except sqlite3.Error as exc:
        logger.warning("chat_turn_logs query failed: %s", type(exc).__name__)
        return [], 0
    finally:
        conn.close()


def _distinct_values(raw: str | None) -> list[str]:
    if not raw:
        return []
    return sorted({item for item in str(raw).split(",") if item})


def list_conversations(
    db_path: str | Path,
    *,
    conversation_id: str | None = None,
    account_id: str | None = None,
    status: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """按同一套筛选条件做会话汇总，按 last_ts 降序、conversation_id 升序返回。"""
    conn = _connect(db_path)
    if conn is None:
        return [], 0
    try:
        where, args = _turn_filters(
            conversation_id=conversation_id,
            account_id=account_id,
            status=status,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        total = int(
            conn.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM chat_turn_logs" + where + " GROUP BY conversation_id)",
                args,
            ).fetchone()[0]
        )
        rows = conn.execute(
            "SELECT conversation_id, MAX(account_id) AS account_id, COUNT(*) AS turn_count, "
            "MIN(ts) AS first_ts, MAX(ts) AS last_ts, "
            "GROUP_CONCAT(DISTINCT model) AS models, GROUP_CONCAT(DISTINCT status) AS statuses "
            "FROM chat_turn_logs" + where + " GROUP BY conversation_id "
            "ORDER BY last_ts DESC, conversation_id ASC LIMIT ? OFFSET ?",
            [*args, int(limit), int(offset)],
        ).fetchall()
        conversations = [
            {
                "conversation_id": row["conversation_id"],
                "account_id": row["account_id"],
                "turn_count": int(row["turn_count"]),
                "first_ts": row["first_ts"],
                "last_ts": row["last_ts"],
                "models": _distinct_values(row["models"]),
                "statuses": _distinct_values(row["statuses"]),
            }
            for row in rows
        ]
        return conversations, total
    except sqlite3.Error as exc:
        logger.warning("chat_turn_logs conversations query failed: %s", type(exc).__name__)
        return [], 0
    finally:
        conn.close()


def count_turns(
    db_path: str | Path,
    *,
    conversation_id: str | None = None,
    account_id: str | None = None,
    status: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
) -> int | None:
    """导出前数命中条数；库不可用或读失败返回 None，由调用方失败关闭。"""
    conn = _connect(db_path)
    if conn is None:
        return None
    try:
        where, args = _turn_filters(
            conversation_id=conversation_id,
            account_id=account_id,
            status=status,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        row = conn.execute("SELECT COUNT(*) FROM chat_turn_logs" + where, args).fetchone()
        return int(row[0]) if row is not None else 0
    except sqlite3.Error as exc:
        logger.warning("chat_turn_logs count failed: %s", type(exc).__name__)
        return None
    finally:
        conn.close()


def iter_turn_batches(
    db_path: str | Path,
    *,
    conversation_id: str | None = None,
    account_id: str | None = None,
    status: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    batch_size: int = 200,
):
    """按 ts, id 升序分批产出导出轮次，供流式响应控制内存。"""
    conn = _connect(db_path)
    if conn is None:
        return
    try:
        where, args = _turn_filters(
            conversation_id=conversation_id,
            account_id=account_id,
            status=status,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        cursor = conn.execute(
            "SELECT * FROM chat_turn_logs" + where + " ORDER BY ts ASC, id ASC", args
        )
        while True:
            rows = cursor.fetchmany(max(1, int(batch_size)))
            if not rows:
                break
            yield [_row_to_turn(row) for row in rows]
    except sqlite3.Error as exc:
        logger.warning("chat_turn_logs export read failed: %s", type(exc).__name__)
    finally:
        conn.close()


def conversation_messages(
    db_path: str | Path,
    conversation_id: str,
    *,
    max_messages: int = 20,
    account_id: str | None = None,
) -> list[dict[str, str]]:
    """把某会话的日志还原成成对的历史消息（user / assistant），用于重启后追查或续聊。"""
    return conversation_history(
        db_path, conversation_id, max_messages=max_messages, account_id=account_id
    )["messages"]
