"""管理面共享数据库连接助手。

admin_handle() 延迟返回 main 模块（读取 ADMIN_DB 等配置，测试可 patch main 属性）；
connect_admin()/table_columns()/readonly_connect() 只封装 sqlite 连接与只读列探测，不包含业务查询。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


def admin_handle():
    from server import main as admin_main

    return admin_main


def readonly_connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def connect_admin(admin_db: str | None, readonly: bool = True) -> sqlite3.Connection | None:
    if not admin_db or not Path(admin_db).exists():
        return None
    if readonly:
        conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
    else:
        conn = sqlite3.connect(admin_db, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    except sqlite3.Error:
        return set()
    return {row[1] for row in rows}
