"""变化识别：限制长度与数量的文本差异片段（V1.2 WP5A）。

输入是清洗后的规范化文本，按行做差异；输出片段带 old / new，长度与数量都有上限。
"""

from __future__ import annotations

import difflib

MAX_DIFF_INPUT_CHARS = 200_000
MAX_FRAGMENTS = 20
MAX_FRAGMENT_CHARS = 2000


def extract_change_fragments(
    old_text: str,
    new_text: str,
    *,
    max_fragments: int = MAX_FRAGMENTS,
    max_chars: int = MAX_FRAGMENT_CHARS,
) -> dict:
    """比较新旧文本，返回 {fragments, truncated, old_lines, new_lines}。"""
    old_value = str(old_text or "")
    new_value = str(new_text or "")
    truncated = False
    if len(old_value) > MAX_DIFF_INPUT_CHARS:
        old_value = old_value[:MAX_DIFF_INPUT_CHARS]
        truncated = True
    if len(new_value) > MAX_DIFF_INPUT_CHARS:
        new_value = new_value[:MAX_DIFF_INPUT_CHARS]
        truncated = True
    if old_value == new_value:
        return {
            "fragments": [],
            "truncated": truncated,
            "old_lines": len(old_value.splitlines()),
            "new_lines": len(new_value.splitlines()),
        }
    old_lines = old_value.splitlines() or [""]
    new_lines = new_value.splitlines() or [""]
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    fragments: list[dict] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_chunk = "\n".join(old_lines[i1:i2])
        new_chunk = "\n".join(new_lines[j1:j2])
        if len(old_chunk) > max_chars:
            old_chunk = old_chunk[: max_chars - 1] + "…"
            truncated = True
        if len(new_chunk) > max_chars:
            new_chunk = new_chunk[: max_chars - 1] + "…"
            truncated = True
        if not old_chunk and new_chunk:
            op = "insert"
        elif old_chunk and not new_chunk:
            op = "delete"
        else:
            op = "replace"
        fragments.append({"op": op, "old": old_chunk, "new": new_chunk})
        if len(fragments) >= max_fragments:
            truncated = True
            break
    return {
        "fragments": fragments,
        "truncated": truncated,
        "old_lines": len(old_lines),
        "new_lines": len(new_lines),
    }
