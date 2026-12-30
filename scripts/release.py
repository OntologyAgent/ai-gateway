#!/usr/bin/env python3
"""升产品版本号：一次改齐代码、锁文件、生产编排，并给 CHANGELOG.md 开新版本段。

版本号只有一个形状：X.Y.Z（不带 v 前缀）。发版在分支上跑本脚本，改动走 PR；发版 PR 由测试代码QA 按发版 PR 门禁合并，合并后由运维工程师按 release-run 执行部署，owner 确认停生产与验活后由运维工程师打 tag。
细节见 /Users/luofisher/.orca/process-rules/release.md。只用标准库，系统自带的 python3 就能跑。

用法：
  python3 scripts/release.py 1.7.0
  python3 scripts/release.py 1.7.0 --date 2026-12-25
  python3 scripts/release.py 1.7.0 --root /path/to/repo
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from pathlib import Path

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 版本号出现的位置。每项是 (相对路径, 要替换的正则, 替换文本, 期望替换次数)。
FILES = [
    (
        "gateway/Cargo.toml",
        re.compile(r'(?m)^(version\s*=\s*)"[^"]+"'),
        r'\g<1>"{version}"',
        1,
    ),
    (
        "gateway/Cargo.lock",
        re.compile(r'(?m)^(name = "ai-gateway-passthrough"\nversion = )"[^"]+"'),
        r'\g<1>"{version}"',
        1,
    ),
    (
        "aigateway-admin/package.json",
        re.compile(r'(?m)^(\s*"version"\s*:\s*)"[^"]+"'),
        r'\g<1>"{version}"',
        1,
    ),
    (
        "aigateway-admin/package-lock.json",
        re.compile(r'(?m)^(\s*"version"\s*:\s*)"[^"]+"'),
        r'\g<1>"{version}"',
        2,
    ),
    (
        "compose.prod.yaml",
        re.compile(r"(?m)^(\s*image:\s*ai-gateway-passthrough:)v\S+$"),
        r"\g<1>v{version}",
        1,
    ),
    (
        "compose.prod.yaml",
        re.compile(r"(?m)^(\s*image:\s*aigateway-admin:)v\S+$"),
        r"\g<1>v{version}",
        1,
    ),
]

CHANGELOG = "CHANGELOG.md"
UNRELEASED_RE = re.compile(r"(?m)^## \[Unreleased\][ \t]*$")
TAG = "[release]"


class InputError(Exception):
    """调用方式或仓库内容不符合预期，和脚本内部错误分开。"""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise InputError(f"找不到文件：{path}") from None


def _validate(version: str, date: str) -> None:
    if not VERSION_RE.match(version):
        raise InputError(f"版本号要写成 X.Y.Z（不带 v 前缀）：{version!r}")
    if not DATE_RE.match(date):
        raise InputError(f"日期要写成 YYYY-MM-DD：{date!r}")
    try:
        datetime.date.fromisoformat(date)
    except ValueError:
        raise InputError(f"日期不存在：{date!r}") from None


def bump(root: Path, version: str, date: str) -> list[str]:
    """把 root 下的版本号同步到 version，并给 CHANGELOG.md 开新版本段。

    先把要写的所有内容算完、校验完，最后才落盘；任何一步不对都不改文件。
    返回改动过的相对路径列表。
    """
    _validate(version, date)
    pending: dict[str, str] = {}
    changed: list[str] = []

    for rel, pattern, template, count in FILES:
        path = root / rel
        text = pending.get(rel, _read(path))
        replacement = template.format(version=version)
        new_text, replaced = pattern.subn(replacement, text, count=count)
        if replaced != count:
            raise InputError(f"{rel} 里没找到 {count} 处版本号（实际找到 {replaced} 处），先核对文件格式")
        if new_text != text:
            pending[rel] = new_text
            if rel not in changed:
                changed.append(rel)

    changelog_path = root / CHANGELOG
    changelog = pending.get(CHANGELOG, _read(changelog_path))
    if re.search(rf"(?m)^## \[{re.escape(version)}\]", changelog):
        raise InputError(f"{CHANGELOG} 里已经有 [{version}] 版本段，不重复发版")
    heading = f"## [Unreleased]\n\n## [{version}] - {date}"
    new_changelog, replaced = UNRELEASED_RE.subn(heading, changelog, count=1)
    if replaced != 1:
        raise InputError(f"{CHANGELOG} 里找不到 '## [Unreleased]' 标题，没法开新版本段")
    pending[CHANGELOG] = new_changelog
    changed.append(CHANGELOG)

    for rel, text in pending.items():
        (root / rel).write_text(text, encoding="utf-8")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="升版本号并给 CHANGELOG.md 开新版本段")
    parser.add_argument("version", help="新版本号，写法 X.Y.Z，不带 v 前缀")
    parser.add_argument("--date", help="版本日期 YYYY-MM-DD，默认今天")
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent),
        help="仓库根目录，默认本脚本上一级",
    )
    args = parser.parse_args(argv)
    date = args.date or datetime.date.today().isoformat()
    root = Path(args.root)

    try:
        changed = bump(root, args.version, date)
    except InputError as exc:
        print(f"{TAG} {exc}", file=sys.stderr)
        return 2

    print(f"{TAG} 版本号升到 {args.version}（{date}），改了这些文件：")
    for rel in changed:
        print(f"  {rel}")
    print(f"{TAG} 下一步：按 /Users/luofisher/.orca/process-rules/release.md 核对 CHANGELOG、提 PR，由测试代码QA 按发版 PR 门禁合并后再构建镜像。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
