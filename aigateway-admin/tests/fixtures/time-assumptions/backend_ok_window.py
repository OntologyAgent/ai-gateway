"""合法样例：相对当前时间的窗口、足够余量，不应命中 R1/R2/R3/R4。"""

from datetime import datetime, timedelta, timezone


def test_relative_window():
    start = datetime.now(timezone.utc) - timedelta(days=30)
    end = datetime.now(timezone.utc) + timedelta(days=30)
    assert start < end
