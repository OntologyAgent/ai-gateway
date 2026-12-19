"""造 / 清一批用量事件（request_id 前缀 seed-a-），只给回归脚本 scripts/check-usage-events.mjs 用。

用法：python3 m051-seed.py seed | cleanup     输出 {"seeded": 14} 或 {"cleaned": true}
用量库默认取本仓库的 .local/db/gw-usage.db，可用环境变量 AGW_LOCAL_DIR 改运行态目录。

14 行怎么分（数字都是脚本断言里点名的）：
  近 1 小时 12 行 —— 模型 m-alpha 5 行、状态 5xx 3 行、状态 401 1 行、组织 org-b 7 行、密钥 key-a1 3 行、项目 proj-x 1 行；
  3 天前 1 行（近 7 天要算进来）；40 天前 1 行（近 30 天不能算进来）。

说明：原来放在 /tmp/m051-seed.py，随临时目录丢了；这一份是照脚本断言反推重写的，只保证上面这些数字，
行里其余字段（模型取值、组织编号、令牌数）不是原样。
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB = os.path.join(os.environ["AGW_LOCAL_DIR"], "db", "gw-usage.db") if os.environ.get("AGW_LOCAL_DIR") else str(Path(__file__).resolve().parent.parent / ".local" / "db" / "gw-usage.db")
PREFIX = "seed-a-"

COLUMNS = (
    "request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, "
    "project_id, project_source, application_id, application_source, tool_id, tool_source, "
    "provider, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, ttft_ms"
)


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
SELECT substr(ts, 1, 10), COALESCE(org_id, ''), COALESCE(org_kind, ''), COALESCE(project_id, ''),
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
    conn.execute(DAILY_DDL)
    conn.execute("DELETE FROM usage_daily")
    conn.execute(REBUILD_DAILY)


def main():
    conn = sqlite3.connect(DB)
    conn.execute("DELETE FROM usage_events WHERE request_id LIKE ?", (PREFIX + "%",))
    if sys.argv[1] == "cleanup":
        rebuild_daily(conn)
        conn.commit()
        print(json.dumps({"cleaned": True}))
        return

    # (几分钟前, 组织, 组织类型, 密钥, 模型, 状态码, 项目)
    plan = [
        (50, "org-a", "internal", "key-a1", "m-alpha", 200, None),
        (45, "org-a", "internal", "key-a1", "m-alpha", 200, None),
        (40, "org-a", "internal", "key-a1", "m-alpha", 200, None),
        (35, "org-b", "internal", "key-b1", "m-alpha", 200, "proj-x"),
        (30, "org-b", "internal", "key-b1", "m-alpha", 401, None),
        (28, "org-b", "internal", "key-b1", "m-beta", 200, None),
        (26, "org-b", "internal", "key-b2", "m-beta", 200, None),
        (24, "org-b", "internal", "key-b2", "m-beta", 200, None),
        (20, "org-b", "internal", "key-b2", "m-beta", 503, None),
        (15, "org-b", "internal", "key-b3", "m-beta", 500, None),
        (10, "org-a", "internal", "key-a2", "m-beta", 502, None),
        (5, "org-a", "internal", "key-a2", "m-beta", 200, None),
        (3 * 24 * 60 - 10, "org-a", "internal", "key-a1", "m-alpha", 200, None),
        (40 * 24 * 60, "org-old", "external", "key-x", "m-alpha", 200, None),
    ]
    rows = []
    for n, (minutes_ago, org, kind, key, model, status, project) in enumerate(plan, start=1):
        subject = "subj-" + key
        rows.append((
            f"{PREFIX}{n:02d}", ts(minutes_ago), "t1", key, "person", subject, org, kind,
            project, "key" if project else None, None, None, None, None,
            "deepseek", model, "ep-x", status, 10, 5, 0, "captured", 500, 200,
        ))
    conn.executemany(
        "INSERT OR REPLACE INTO usage_events (" + COLUMNS + ") VALUES (" + ",".join("?" * 24) + ")",
        rows,
    )
    rebuild_daily(conn)
    conn.commit()
    print(json.dumps({"seeded": len(rows)}))


if __name__ == "__main__":
    main()
