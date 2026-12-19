"""管理面与对话共享的目录常量：价格列清单、币种、限额与编号形状。"""

from __future__ import annotations

import re

PRICE_COLUMNS = (
    "id", "version", "provider_id", "model", "native_format", "currency",
    "input_price_micros", "output_price_micros", "cache_read_price_micros",
    "cache_write_price_micros", "effective_from", "effective_to", "note",
    "created_at", "change_id",
)

PRICE_CURRENCIES = ("USD", "CNY")
MAX_PRICE_MICROS = 1_000_000_000
MAX_NOTE_CHARS = 256

#: 编号形状：小写字母、数字、- 和 _，1–64 个字符（pricing / chat_write / 接入点共用）。
ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
