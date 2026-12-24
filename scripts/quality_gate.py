#!/usr/bin/env python3
"""质量门槛的「只升不降」检查。只用标准库，系统自带的 python3 就能跑。

基线在 scripts/quality-gate.conf，一行一个 KEY=VALUE：以 _MIN 结尾的是下限（越高越好），
以 _MAX 结尾的是上限（越低越好）。

  quality_gate.py compare OLD NEW      基线文件本身只许向好：_MIN 不许调低、_MAX 不许调高、已有的键不许删
  quality_gate.py check KEY VALUE ...  实测值和基线比，一次可以比多组
  quality_gate.py lint [FILE]          读 oxlint -f json 的输出（不给文件就读标准输入），按规则逐项比
  quality_gate.py clippy [FILE]        读 cargo clippy --message-format=json 的输出，按 lint 名逐项比

check、lint、clippy 的规则：下限低了不过；上限高了不过；上限比基线还低也不过——要把 quality-gate.conf 里的
数字一起改小，这次改善才算数，不然下次又可以加回来。lint / clippy 里没列进基线的规则按 0 条算。

compare 由 CI 拿 PR 里的文件和 main 上的比。main 只能通过这样的 PR 修改，所以这里就是「只升不降」
真正生效的地方；文件本身放在仓库里是拦不住人的。OLD 里一个门槛都没有时算输入有问题：取错了文件、
取空了，都不能当成「没有旧门槛」放过去。

退出码：0 通过，1 没过门，2 输入有问题（文件格式不对、工具输出读不懂）。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

DEFAULT_BASELINE = Path(__file__).resolve().with_name("quality-gate.conf")
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*_(MIN|MAX)$")
TAG = "[quality-gate]"


class InputError(Exception):
    """输入本身有问题（文件格式不对、oxlint 输出读不懂），和「没过门」是两回事。"""


def load_baseline(path: str) -> dict:
    """读 KEY=VALUE；# 开头是注释。键名不合规、值不是非负数、同一个键出现两次都算输入有问题。"""
    values = {}
    for lineno, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not KEY_RE.match(key):
            raise InputError(f"{path}:{lineno}：不是 KEY=VALUE，或者键名不是以 _MIN / _MAX 结尾：{line}")
        try:
            number = float(value.strip())
        except ValueError:
            raise InputError(f"{path}:{lineno}：值不是数字：{line}") from None
        if not math.isfinite(number) or number < 0:
            raise InputError(f"{path}:{lineno}：值不能是负数或无穷：{line}")
        if key in values:
            raise InputError(f"{path}:{lineno}：{key} 出现了两次")
        values[key] = number
    return values


def compare(old: dict, new: dict) -> list:
    """基线文件从 old 改成 new 有没有变坏。返回所有变坏的地方，空列表 = 没有。"""
    problems = []
    for key, before in old.items():
        after = new.get(key)
        if after is None:
            problems.append(f"{key}：被删掉了（原来 {before:g}），门槛不许删")
        elif key.endswith("_MIN") and after < before:
            problems.append(f"{key}：下限从 {before:g} 调低到 {after:g}")
        elif key.endswith("_MAX") and after > before:
            problems.append(f"{key}：上限从 {before:g} 放宽到 {after:g}")
    return problems


def judge(key: str, baseline: float, measured: float, label: str = "") -> list:
    """实测值能不能过门。返回不过的原因，空列表 = 过。label 是给人看的名字，默认用键名。"""
    name = label or key
    if key.endswith("_MIN"):
        if measured < baseline:
            return [f"{name}：实测 {measured:g}，低于下限 {baseline:g}"]
        return []
    if measured > baseline:
        return [f"{name}：实测 {measured:g}，超过上限 {baseline:g}"]
    if measured < baseline:
        return [
            f"{name}：实测 {measured:g}，比上限 {baseline:g} 低。"
            f"把 quality-gate.conf 里的 {key} 改成 {measured:g}，把这次的改善固定下来"
        ]
    return []


def lint_key(code: str) -> str:
    """oxlint 的规则名变成本文件里的键名：react(set-state-in-effect) → LINT_REACT_SET_STATE_IN_EFFECT_MAX。"""
    return "LINT_" + re.sub(r"[^A-Za-z0-9]+", "_", code).strip("_").upper() + "_MAX"


def lint_report(text: str, baseline: dict):
    """oxlint 的 JSON → (不过的原因, 告警总数)。error 一条都不能有；warning 按规则和基线比。"""
    try:
        diagnostics = json.loads(text)["diagnostics"]
        items = [(str(item["code"]), item["severity"]) for item in diagnostics]
    except (ValueError, KeyError, TypeError):
        raise InputError("oxlint 的输出读不懂：确认命令是 oxlint -f json") from None
    # 空对象、空字符串迭代起来也是空的，上面拦不住；结构不对不能当成「零条告警」放过去
    if not isinstance(diagnostics, list):
        raise InputError("oxlint 的输出读不懂：diagnostics 不是列表")
    warnings = Counter(code for code, severity in items if severity != "error")
    errors = len(items) - sum(warnings.values())
    problems = []
    if errors:
        problems.append(f"有 {errors} 个 error：先跑 npm run lint 看具体位置")
    for code, count in sorted(warnings.items()):
        key = lint_key(code)
        problems.extend(judge(key, baseline.get(key, 0), count, label=f"{key}（规则 {code}）"))
    return problems, len(items)


def clippy_key(code: str) -> str:
    """cargo 输出里的 lint 名变成本文件里的键名：clippy::unwrap_used → CLIPPY_UNWRAP_USED_MAX。"""
    return "CLIPPY_" + re.sub(r"[^A-Za-z0-9]+", "_", code.removeprefix("clippy::")).strip("_").upper() + "_MAX"


def clippy_report(text: str, baseline: dict):
    """cargo clippy --message-format=json 的输出（一行一个 JSON）→ (不过的原因, 告警总数)。

    只看 compiler-message：error 一条都不能有；warning 按 lint 名和基线比。必须读到 build-finished，
    否则算输入有问题——cargo 中途退出、管道断了，都不能当成「零条告警」放过去。
    """
    warnings = Counter()
    errors = []
    build_failed = False
    finished = False
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
            reason = message["reason"]
        except (ValueError, KeyError, TypeError):
            raise InputError(f"cargo 的输出第 {lineno} 行读不懂：确认命令带 --message-format=json") from None
        if reason == "build-finished":
            finished = True
            build_failed = not message.get("success")
        elif reason == "compiler-message":
            detail = message["message"]
            if detail["level"] == "error":
                errors.append(detail.get("rendered") or f"{detail.get('message')}（{(detail.get('code') or {}).get('code')}）")
            elif detail["level"] == "warning":
                warnings[((detail.get("code") or {}).get("code") or "unknown")] += 1
    if not finished:
        raise InputError("没读到 cargo 的 build-finished：cargo 可能中途退出了，不能当成零条告警")

    problems = []
    if errors:
        problems.append(f"有 {len(errors)} 条编译错误，前几条：\n" + "\n".join(errors[:10]))
    if build_failed:
        problems.append("cargo 没有跑成功（build-finished 里 success=false）")
    for code, count in sorted(warnings.items()):
        key = clippy_key(code)
        problems.extend(judge(key, baseline.get(key, 0), count, label=f"{key}（{code}）"))
    return problems, sum(warnings.values())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="质量门槛的只升不降检查，基线在 scripts/quality-gate.conf")
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE), help="基线文件，默认是脚本旁边的 quality-gate.conf")
    sub = parser.add_subparsers(dest="command", required=True)
    compare_parser = sub.add_parser("compare", help="基线文件只许向好")
    compare_parser.add_argument("old")
    compare_parser.add_argument("new")
    check_parser = sub.add_parser("check", help="实测值和基线比")
    check_parser.add_argument("pairs", nargs="+", metavar="KEY VALUE")
    lint_parser = sub.add_parser("lint", help="oxlint 的 JSON 输出和基线比")
    lint_parser.add_argument("file", nargs="?", help="不给就读标准输入")
    clippy_parser = sub.add_parser("clippy", help="cargo clippy --message-format=json 的输出和基线比")
    clippy_parser.add_argument("file", nargs="?", help="不给就读标准输入")
    args = parser.parse_args(argv)

    problems = []
    try:
        if args.command == "compare":
            old = load_baseline(args.old)
            if not old:
                raise InputError(f"{args.old} 里一个门槛都没有：main 上的基线文件取错了或取空了，不能放行")
            problems = compare(old, load_baseline(args.new))
            headline = "基线比原来变坏了，门槛只升不降："
        elif args.command == "check":
            if len(args.pairs) % 2:
                raise InputError("check 要成对给 KEY VALUE")
            baseline = load_baseline(args.baseline)
            for key, raw in zip(args.pairs[0::2], args.pairs[1::2]):
                if key not in baseline:
                    raise InputError(f"{key}：{args.baseline} 里没有这一项")
                try:
                    measured = float(raw)
                except ValueError:
                    raise InputError(f"{key}：实测值不是数字：{raw}") from None
                key_problems = judge(key, baseline[key], measured)
                if not key_problems:
                    kind = "下限" if key.endswith("_MIN") else "上限"
                    print(f"{TAG} {key} 实测 {measured:g}，{kind} {baseline[key]:g}，通过")
                problems.extend(key_problems)
            headline = "没过门："
        else:
            baseline = load_baseline(args.baseline)
            text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
            if args.command == "lint":
                problems, total = lint_report(text, baseline)
                summary = f"前端 lint：{total} 条存量告警"
                hint = "具体在哪一行：npm run lint"
            else:
                problems, total = clippy_report(text, baseline)
                summary = f"Rust clippy：{total} 条存量告警"
                hint = "具体在哪一行：cargo clippy --locked -- -W clippy::unwrap_used -W clippy::expect_used"
            headline = "没过门："
            if not problems:
                print(f"{TAG} {summary}，都没超过基线")
    except InputError as exc:
        print(f"{TAG} 输入有问题：{exc}", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError) as exc:
        print(f"{TAG} 读不到文件：{exc}", file=sys.stderr)
        return 2

    if problems:
        print(f"{TAG} {headline}", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        if args.command in ("lint", "clippy"):
            print(f"  {hint}", file=sys.stderr)
        return 1
    if args.command == "compare":
        print(f"{TAG} 基线没有变坏")
    return 0


if __name__ == "__main__":
    sys.exit(main())
