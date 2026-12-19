"""造/清一批用量事件（request_id 前缀 seed-impact-），只用于影响面的校验。"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

# 用量库位置：默认在本仓库的 .local/db 下（与各回归脚本的 LOCAL 一致）；用环境变量 AGW_LOCAL_DIR 改运行态目录
_HERE = os.path.dirname(os.path.abspath(__file__))
_LOCAL = os.environ.get("AGW_LOCAL_DIR") or os.path.normpath(os.path.join(_HERE, "..", ".local"))
DB = os.path.join(_LOCAL, "db", "gw-usage.db")
REG_DB = os.path.join(_LOCAL, "db", "gw-reg.db")
PREFIX = "seed-impact-"


def day_offset_minutes():
    """统计时区偏移（登记库 settings.usage.day_offset）；没配、读不了按 UTC。"""
    try:
        conn = sqlite3.connect(REG_DB)
        try:
            row = conn.execute("SELECT value FROM settings WHERE key='usage.day_offset'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0
    raw = (row[0] if row and row[0] else "UTC").strip().upper()
    if raw in ("UTC", "Z", ""):
        return 0
    matched = re.fullmatch(r"([+-])(\d{2}):(\d{2})", raw)
    if not matched:
        return 0
    sign = 1 if matched.group(1) == "+" else -1
    return sign * (int(matched.group(2)) * 60 + int(matched.group(3)))


def ts(minutes_ago):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

DAILY_DDL = """CREATE TABLE IF NOT EXISTS usage_daily (
    day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL,
    application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL,
    endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
    rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL,
    not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
    PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
)"""

REBUILD_DAILY = """INSERT INTO usage_daily (
    day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code,
    calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts
)
SELECT substr(datetime(ts, ?), 1, 10), COALESCE(org_id, ''), COALESCE(org_kind, ''), COALESCE(project_id, ''),
       COALESCE(application_id, ''), COALESCE(virtual_key_id, ''), COALESCE(model, ''), COALESCE(provider, ''),
       COALESCE(endpoint_id, ''), COALESCE(status_code, 0), COUNT(*),
       COALESCE(SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END), 0),
       COALESCE(SUM(CASE WHEN status_code IN (401, 429) THEN 1 ELSE 0 END), 0),
       COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0), COALESCE(SUM(cached_tokens), 0),
       COALESCE(SUM(CASE WHEN usage_state = 'not_captured' THEN 1 ELSE 0 END), 0), COALESCE(MAX(ts), '')
FROM usage_events
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
"""


def rebuild_daily(conn):
    offset = day_offset_minutes()
    conn.execute(DAILY_DDL)
    conn.execute("DELETE FROM usage_daily")
    conn.execute(REBUILD_DAILY, (f"{offset:+d} minutes",))
    conn.execute("CREATE TABLE IF NOT EXISTS usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "INSERT OR REPLACE INTO usage_meta (key, value) VALUES ('day_offset_minutes', ?)",
        (str(offset),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO usage_meta (key, value) VALUES ('rebuilt_at', ?)",
        (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),),
    )


def main():
    conn = sqlite3.connect(DB)
    conn.execute("DELETE FROM usage_events WHERE request_id LIKE ?", (PREFIX + "%",))
    if sys.argv[1] == "cleanup":
        rebuild_daily(conn)
        conn.commit()
        print(json.dumps({"cleaned": True}))
        return
    rows = []
    n = 0

    def add(minutes_ago, org, kind, key, model, calls):
        nonlocal n
        for _ in range(calls):
            n += 1
            rows.append((
                PREFIX + f"{n:02d}", ts(minutes_ago), "t1", key, "person", "subj-" + key, org, kind,
                None, None, None, None, None, None, "deepseek", model, "ep-x", 200, 10, 5, 0, "captured", 500, 200,
            ))

    # deepseek-v4-pro：外部组织两把密钥 5 次；内部组织一把密钥 3 次
    add(60, "org-ext", "external", "k-1", "deepseek-v4-pro", 3)
    add(70, "org-ext", "external", "k-2", "deepseek-v4-pro", 2)
    add(80, "org-int", "internal", "k-3", "deepseek-v4-pro", 3)
    # deepseek-flash：内部组织同一把密钥 2 次
    add(90, "org-int", "internal", "k-3", "deepseek-flash", 2)
    # 40 天前的那条：超出时间窗，不该被算进去
    add(40 * 24 * 60, "org-old", "external", "k-9", "deepseek-v4-pro", 1)
    conn.executemany(
        "INSERT OR REPLACE INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, project_id, project_source, application_id, application_source, tool_id, tool_source, provider, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, ttft_ms) VALUES ("
        + ",".join("?" * len(rows[0])) + ")",
        rows,
    )
    rebuild_daily(conn)
    conn.commit()
    print(json.dumps({"seeded": len(rows)}))


if __name__ == "__main__":
    main()
