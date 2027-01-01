#!/usr/bin/env python3
"""功能 PR 的 AC 覆盖映射机械检查。

在 CI 中核对：
1. PR 正文用 Closes/Fixes/Refs 关联了 Issue（流程与文档类和依赖升级 PR 跳过）。
2. Issue 正文的每条 AC-x 都在测试方案 docs/test/<号>-*.md 的「逐条 AC 覆盖」或「逐条验收条件（AC）覆盖」小节中有对应条目，
   且该行写明了测试名或人工验收方式。
支持纯离线模式（--issue-body-file + --test-plan）用于单测与本地预检。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path


PRODUCT_CODE_PREFIXES = (
    "gateway/src/",
    "aigateway-admin/server/",
    "aigateway-admin/src/",
)

# dependabot 在 GraphQL/REST 中显示为 dependabot[bot] 或 app/dependabot
DEPENDABOT_AUTHOR_LOGINS = {"dependabot[bot]", "app/dependabot"}


def is_dependency_upgrade_pr(pr: dict) -> bool:
    """依赖升级 PR（dependabot 作者或 dependencies 标签）豁免 Issue 关联与 AC 覆盖映射。"""
    author = pr.get("author") or {}
    login = (author.get("login") or "").strip().lower()
    if login in DEPENDABOT_AUTHOR_LOGINS:
        return True
    labels = pr.get("labels") or []
    names = {l.get("name", "") if isinstance(l, dict) else str(l) for l in labels}
    return "dependencies" in names


def is_test_file(path: str) -> bool:
    """测试模块与测试目录改动不算产品代码（如 Rust tests.rs / *_tests.rs / tests/ 目录）。"""
    name = path.rsplit("/", 1)[-1]
    return "/tests/" in path or name == "tests.rs" or name.endswith("_tests.rs")


def touches_product_code(files: list[str]) -> bool:
    for f in files:
        if is_test_file(f):
            continue
        if f.startswith(PRODUCT_CODE_PREFIXES) or f in ("gateway/Cargo.toml", "gateway/Cargo.lock"):
            return True
    return False


def run_gh(args: list[str]) -> str:
    result = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} 失败: {result.stderr.strip()[:300]}")
    return result.stdout


def extract_issue_numbers(pr_body: str) -> list[int]:
    nums: list[int] = []
    for match in re.finditer(
        r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?)\s*:?\s+#(\d+)",
        pr_body,
        re.IGNORECASE,
    ):
        n = int(match.group(1))
        if n not in nums:
            nums.append(n)
    return nums


def extract_ac_ids(issue_body: str) -> list[str]:
    acs: set[str] = set()
    for match in re.finditer(r"\bAC-(\d+)\b", issue_body):
        acs.add(f"AC-{int(match.group(1))}")
    return sorted(acs, key=lambda s: int(s.split("-")[1]))


def coverage_section_lines(test_plan_text: str) -> list[str]:
    lines = test_plan_text.splitlines()
    section: list[str] = []
    in_section = False
    base_level = 0
    for line in lines:
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            level = len(m.group(1))
            title = m.group(2).strip()
            if not in_section and "AC" in title and "覆盖" in title:
                in_section = True
                base_level = level
                continue
            if in_section and level <= base_level:
                break
        if in_section:
            section.append(line)
    return section


def check_coverage(issue_body: str, test_plan_text: str) -> list[str]:
    acs = extract_ac_ids(issue_body)
    errors: list[str] = []
    if not acs:
        return ["Issue 正文未找到任何 AC-x 编号，无法核对覆盖映射"]
    sec_lines = coverage_section_lines(test_plan_text)
    if not sec_lines:
        return ["测试方案缺少「逐条 AC 覆盖」或「逐条验收条件（AC）覆盖」小节"]

    for ac in acs:
        # 在覆盖小节中找到提及该 AC 编号的非表头行
        candidate_lines = [
            l for l in sec_lines
            if re.search(rf"\b{re.escape(ac)}\b", l)
            and not re.match(r"^\s*\|?\s*(?:-+|验收条件|AC\s*编号)", l.strip())
        ]
        if not candidate_lines:
            errors.append(f"{ac}: 在「逐条 AC 覆盖」或「逐条验收条件（AC）覆盖」小节中未找到对应条目")
            continue
        # 至少一行不是空白占位（要求行内除 AC 编号外还有实际文字）
        substantive = []
        for l in candidate_lines:
            stripped = l.replace("|", " ").replace("---", " ").strip()
            rest = re.sub(rf"\b{re.escape(ac)}\b", "", stripped).strip(" -—:：")
            if len(rest) >= 4 and not rest.startswith("待补充") and rest != "TODO":
                substantive.append(l)
        if not substantive:
            errors.append(f"{ac}: 覆盖条目为空或仍是占位文字（需写明测试名或人工验收步骤）")
    return errors


def find_test_plan(repo_root: Path, issue_num: int) -> Path | None:
    test_dir = repo_root / "docs" / "test"
    if not test_dir.is_dir():
        return None
    matches = sorted(test_dir.glob(f"{issue_num}-*.md"))
    return matches[0] if matches else None


def is_process_doc_issue(issue: dict) -> bool:
    title = issue.get("title", "")
    labels = {l.get("name", "") for l in issue.get("labels", [])}
    return title.startswith("[流程与文档]") or "流程与文档" in labels


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="AC 覆盖映射机械检查")
    parser.add_argument("--pr", type=int, help="PR 编号（在线 gh 模式）")
    parser.add_argument("--repo", default="OntologyAgent/ai-gateway", help="owner/repo")
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--issue-body-file", help="离线模式：Issue 正文文件")
    parser.add_argument("--test-plan", help="离线模式：测试方案文件路径")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root)

    if args.issue_body_file:
        issue_body = Path(args.issue_body_file).read_text(encoding="utf-8")
        if not args.test_plan:
            print("[ac-coverage] 离线模式需同时提供 --test-plan", file=sys.stderr)
            return 2
        plan_text = Path(args.test_plan).read_text(encoding="utf-8")
        errors = check_coverage(issue_body, plan_text)
        if errors:
            for e in errors:
                print(f"[ac-coverage] {e}", file=sys.stderr)
            return 1
        print("[ac-coverage] AC 覆盖映射检查通过")
        return 0

    if not args.pr:
        print("[ac-coverage] 请提供 --pr（在线模式）或 --issue-body-file + --test-plan（离线模式）", file=sys.stderr)
        return 2

    pr = json.loads(
        run_gh(["pr", "view", str(args.pr), "-R", args.repo, "--json", "body,state,files,author,labels"])
    )
    if pr.get("state") != "OPEN":
        print(f"[ac-coverage] PR #{args.pr} 非 OPEN（{pr.get('state')}），跳过")
        return 0
    if is_dependency_upgrade_pr(pr):
        print(f"[ac-coverage] PR #{args.pr} 为依赖升级 PR（dependabot / dependencies 标签），跳过 Issue 关联与 AC 覆盖检查")
        return 0

    issue_numbers = extract_issue_numbers(pr.get("body") or "")
    if not issue_numbers:
        pr_files = [f.get("path", "") for f in pr.get("files", [])]
        if touches_product_code(pr_files):
            print(f"[ac-coverage] PR #{args.pr} 修改了产品代码，但正文未用 Closes/Fixes/Refs #编号 关联 Issue", file=sys.stderr)
            return 1
        print(f"[ac-coverage] PR #{args.pr} 未改产品代码且未关联功能 Issue（流程/工具类改动），跳过")
        return 0

    errors: list[str] = []
    checked_any = False
    for num in issue_numbers:
        issue = json.loads(run_gh(["issue", "view", str(num), "-R", args.repo, "--json", "title,body,labels"]))
        if is_process_doc_issue(issue):
            print(f"[ac-coverage] #{num} 属流程与文档类议题，跳过 AC 覆盖检查")
            continue
        checked_any = True
        plan_path = find_test_plan(repo_root, num)
        if plan_path is None:
            errors.append(f"#{num}: 缺少测试方案文件 docs/test/{num}-*.md")
            continue
        plan_errors = check_coverage(issue.get("body") or "", plan_path.read_text(encoding="utf-8"))
        errors.extend(f"#{num}（{plan_path.name}）: {e}" for e in plan_errors)

    if errors:
        for e in errors:
            print(f"[ac-coverage] {e}", file=sys.stderr)
        print(f"[ac-coverage] 共 {len(errors)} 个覆盖映射问题", file=sys.stderr)
        return 1

    if not checked_any:
        print("[ac-coverage] 所有关联议题均为流程与文档类，跳过")
    else:
        print("[ac-coverage] 关联功能议题的 AC 覆盖映射检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
