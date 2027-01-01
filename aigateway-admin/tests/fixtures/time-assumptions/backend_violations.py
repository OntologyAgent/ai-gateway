"""时间假设检查器违规样例（后端测试）：R1–R4 各一处或多处。"""

from datetime import datetime, timedelta, timezone

UTC_TODAY = datetime.now(timezone.utc).date()  # r1-hit


def fixed_date_assert():
    now = datetime.now(timezone.utc)
    assert now.date().isoformat() == "2027-01-01"  # r2-hit


def expiry_fixture():
    return {"expires_at": "2027-01-01T00:00:00Z"}  # r3-expiry-hit


def effective_fixture():
    return {"effective_from": "2026-01-01T00:00:00Z"}  # r3-effective-hit


def clock_reader_for_r3():
    return datetime.now(timezone.utc)


def near_threshold_fixture():
    return datetime.now(timezone.utc) + timedelta(seconds=5)  # r4-hit
