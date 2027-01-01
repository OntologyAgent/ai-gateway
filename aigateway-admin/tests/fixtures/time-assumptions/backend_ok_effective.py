"""合法样例：生效期固定日期字面量，但文件不读真实时钟、也不断言当前/本期/今日，不应命中 R3。"""


def test_fixed_effective_range_parse():
    item = {"effective_from": "2026-01-01T00:00:00Z", "effective_to": "2026-12-31T00:00:00Z"}
    assert item["effective_from"].startswith("2026-01-01")
