"""读库共享小助手：可选列探测、SELECT 拼接、JSON 列表列解码与 RFC 3339 到期解析。

从 main.py 迁出；server.main 仍重导出这些名字，既有调用方通过 main._... 动态解析不变。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime

# 带时区的秒级 RFC 3339，和网关读取端认的同一种形状（小数秒、不带时区都不算）
_RFC3339_SECONDS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[Zz]|[+-]\d{2}:\d{2})$")


def _optional_columns(conn: sqlite3.Connection, table: str, wanted: tuple[str, ...]) -> list[str]:
    """这张表实际有哪些列：返回 wanted 里存在的那几个，顺序照 wanted。

    表名、列名都来自上面的代码常量，不接外部输入，所以可以直接拼进 PRAGMA。
    """
    present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    return [column for column in wanted if column in present]


def _select_columns(alias: str, columns: list[str]) -> str:
    """把存在的列拼成「, 别名.列」接在 SELECT 末尾；一个都没有就什么都不加。"""
    return "".join(f", {alias}.{column}" for column in columns)


def _decode_json_lists(row: dict) -> None:
    """把行里的 JSON 数组列（input_modalities / effort_levels）从文本解成列表。

    三种状态要分得清，口径是：
    - 键不存在（库缺这一列）：跳过；
    - NULL、空串、不是合法 JSON、不是数组：一律置 None，也就是「没登记」；
    - 数组：原样给。[] 表示「登记过、这个模型不提供档位」，不能并进 None。
    """
    for key in ("input_modalities", "effort_levels"):
        if key not in row:
            continue
        raw = row[key]
        value = None
        if isinstance(raw, str) and raw.strip():
            try:
                value = json.loads(raw)
            except ValueError:
                value = None
        row[key] = value if isinstance(value, list) else None


def _rfc3339_unix(value: object) -> int | None:
    """带时区的 RFC 3339 → Unix 秒。读不出来返回 None。

    和网关的到期判定同一条规则：只认带时区的秒级写法，按 Unix 秒比、现在 >= 到期算过期。
    """
    if not isinstance(value, str) or not _RFC3339_SECONDS.match(value):
        return None
    try:
        return int(datetime.fromisoformat(value[:-1] + "+00:00" if value[-1] in "Zz" else value).timestamp())
    except ValueError:
        return None
