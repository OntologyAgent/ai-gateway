# 单命中违规样例：R4 贴近秒阈值（偏移 5 秒）。
from datetime import datetime, timedelta, timezone


def near_threshold():
    return datetime.now(timezone.utc) + timedelta(seconds=5)  # r4-hit
