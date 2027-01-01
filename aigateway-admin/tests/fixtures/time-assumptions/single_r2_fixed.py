# 单命中违规样例：R2 真实时钟与固定日历日期断言混用。
from datetime import datetime, timezone


def fixed_date_assert():
    now = datetime.now(timezone.utc)
    assert now.date().isoformat() == "2027-01-01"  # r2-hit
