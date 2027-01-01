# 单命中违规样例：R1 模块加载取当前日期作共享基准。
from datetime import datetime, timezone

TODAY = datetime.now(timezone.utc).date().isoformat()  # r1-hit
