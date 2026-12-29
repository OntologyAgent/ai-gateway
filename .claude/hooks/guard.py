#!/usr/bin/env python3
"""Claude Code PreToolUse 守卫：把 AGENTS.md 里几条硬规矩落成拦截。

只拦明确的危险动作：跳过钩子、cargo clean、强推、硬重置，以及读取本机口令目录。
唯一放行的是测试环境验收账号的只读登录途径：Bash 精确执行
`grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env`；
其余读取 .local/、keys/ 的调用（含 prod.env、env.sh、prod/data/、db/）照常拦截。
其余命令不放行也不拦截，照常走权限确认。输入是 Claude Code 传进来的 JSON，读不懂就放行。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# 测试环境验收账号的唯一只读途径：严格匹配整条命令，只取 test.env 里这两个变量。
UAT_CREDENTIAL_READ = re.compile(
    r"grep[ \t]+-E[ \t]+"
    r"(?:'\^UAT_ADMIN_\(LOGIN\|PASSWORD\)='|\"\^UAT_ADMIN_\(LOGIN\|PASSWORD\)=\")"
    r"[ \t]+aigateway-admin/\.local/test\.env"
)

BASH_RULES = [
    (
        re.compile(r"--no-verify"),
        "不要用 --no-verify 跳过钩子。先修到门禁通过；确需跳过要用户明确同意，并在 PR 里写明理由。",
    ),
    (
        re.compile(r"\bcargo\s+clean\b"),
        "不要跑 cargo clean：Rust 构建产物在仓库外共用，会清掉别的工作树的产物。",
    ),
    (
        re.compile(r"\bgit\s+push\b[^\n]*(?:--force-with-lease\b|--force\b|(?:^|\s)-f(?:\s|$))"),
        "不要让智能体强推。需要强推时请用户自己执行。",
    ),
    (
        re.compile(r"\bgit\s+reset\s+--hard\b"),
        "不要执行 git reset --hard。先确认要丢掉的改动属于自己，或交给用户处理。",
    ),
    (
        re.compile(
            r"(?:\b(?:cat|head|tail|sed|awk|grep|less|more|xxd|base64|cp|scp|source|echo)\b|(?:^|[;&|]\s*)\.\s)"
            r"[^\n]*(?:\.local/[^\s\"']+|[\s\"'=](?:\./)?keys/[^\s\"']+)"
        ),
        "不要读取、复制或打印 .local/ 与 keys/ 里的本机口令和库；测试环境验收账号只用文档里的 grep 命令读取。",
    ),
]


def bash_denial(command: str) -> str | None:
    if UAT_CREDENTIAL_READ.fullmatch(command.strip()):
        return None
    for pattern, reason in BASH_RULES:
        if pattern.search(command):
            return reason
    return None


def deny(reason: str) -> int:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            },
            ensure_ascii=False,
        )
    )
    return 0


def secret_path(raw: str) -> bool:
    """读的是 .local/ 下文件，或仓库根 keys/ 下的文件；相对路径按仓库根解析。"""
    try:
        path = Path(raw)
        if not path.is_absolute():
            path = REPO_ROOT / path
        rel = path.resolve().relative_to(REPO_ROOT)
    except (OSError, ValueError):
        return False
    if ".local" in rel.parts:
        return True
    return rel.parts[:1] == ("keys",)


def read_denial(raw: str) -> str | None:
    if secret_path(raw):
        return (
            "不要用 Read/Grep/Glob 读 .local/ 与 keys/ 里的本机口令和库；"
            "测试环境验收账号在仓库根目录用 Bash 跑文档里的 grep 命令读取。"
        )
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    reason = None
    if tool == "Bash":
        reason = bash_denial(str(tool_input.get("command") or ""))
    elif tool == "Read":
        reason = read_denial(str(tool_input.get("file_path") or ""))
    elif tool in ("Grep", "Glob"):
        raw_path = str(tool_input.get("path") or "")
        reason = read_denial(raw_path) if raw_path else None
    return deny(reason) if reason else 0


if __name__ == "__main__":
    sys.exit(main())
