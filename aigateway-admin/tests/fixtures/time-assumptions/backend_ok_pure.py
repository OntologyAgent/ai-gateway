"""合法纯解析样例：无真实时钟参与，输入输出都固定，不应命中 R1/R2/R4。"""

from datetime import datetime


def test_parse_fixed_timestamp():
    parsed = datetime.fromisoformat("2026-12-15T08:00:00+00:00")
    assert parsed.strftime("%Y-%m-%d %H:%M") == "2026-12-15 08:00"
