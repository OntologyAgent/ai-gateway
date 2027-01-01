# 单命中可豁免样例：R3 到期字段固定日期，固定输入纯格式化展示。
def format_fixed_expiry_fixture():
    payload = {"expires_at": "2026-12-15T08:00:00Z"}  # r3-hit
    return payload["expires_at"].replace("T", " ")
