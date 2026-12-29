#!/usr/bin/env python3
"""AI-Gateway 流程规则自检。

检查规则文档、模板、技能与 orca.yaml 中的旧口径、固定章节、失效引用、
行号引用以及状态/角色名一致性。只依赖 Python 标准库。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote


def load_config(root: Path) -> dict:
    path = root / "scripts" / "process-rules.json"
    return json.loads(path.read_text(encoding="utf-8"))


def display(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def collect_files(root: Path, config: dict) -> tuple[list[Path], list[str]]:
    files: set[Path] = set()
    errors: list[str] = []
    for rel in config.get("scan_files", []):
        path = root / rel
        if not path.is_file():
            errors.append(f"{rel}: 配置要求的规则文件不存在")
        else:
            files.add(path)
    for pattern in config.get("scan_globs", []):
        for path in root.glob(pattern):
            if path.is_file():
                files.add(path)
    return sorted(files), errors


def check_forbidden_phrases(root: Path, files: list[Path], config: dict) -> list[str]:
    errors: list[str] = []
    phrases = config.get("forbidden_phrases", [])
    for path in files:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for phrase in phrases:
                if phrase in line:
                    errors.append(f"{display(root, path)}:{lineno}: 出现禁止的旧口径「{phrase}」")
    return errors


def check_required_sections(root: Path, config: dict) -> list[str]:
    errors: list[str] = []
    for rel, sections in config.get("required_sections", {}).items():
        path = root / rel
        if not path.is_file():
            errors.append(f"{rel}: 配置要求的文档不存在")
            continue
        headings = {line.strip() for line in path.read_text(encoding="utf-8").splitlines()}
        for section in sections:
            if section not in headings:
                errors.append(f"{rel}: 缺少固定章节「{section}」")
    return errors


def check_templates(root: Path, config: dict) -> list[str]:
    errors: list[str] = []
    issue_dir = root / ".github" / "ISSUE_TEMPLATE"
    for name, expected in config.get("issue_template_sections", {}).items():
        path = issue_dir / name
        if not path.is_file():
            errors.append(f".github/ISSUE_TEMPLATE/{name}: 模板不存在")
            continue
        text = path.read_text(encoding="utf-8")
        ids = set(re.findall(r"^\s+id:\s*([A-Za-z0-9_-]+)\s*$", text, re.M))
        missing = [section for section in expected if section not in ids]
        if missing:
            errors.append(
                f".github/ISSUE_TEMPLATE/{name}: 缺少必填章节 id: {', '.join(missing)}"
            )

    pr_path = root / ".github" / "pull_request_template.md"
    expected_pr = config.get("pull_request_template_sections", [])
    if expected_pr:
        if not pr_path.is_file():
            errors.append(".github/pull_request_template.md: 模板不存在")
        else:
            headings = {
                line.strip()
                for line in pr_path.read_text(encoding="utf-8").splitlines()
            }
            for section in expected_pr:
                if section not in headings:
                    errors.append(f".github/pull_request_template.md: 缺少固定章节「{section}」")
    return errors


def strip_fenced_blocks(text: str) -> str:
    lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            lines.append("")
            continue
        lines.append("" if in_fence else line)
    return "\n".join(lines)


def github_slug(text: str) -> str:
    text = text.strip().lower()
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[`*_~]", "", text)
    text = re.sub(r"[^\w\s\u4e00-\u9fff-]", "", text)
    text = re.sub(r"\s+", "-", text).strip("-")
    return text


def collect_anchors(path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^#{1,6}\s+(.*)$", line)
        if not match:
            continue
        raw = re.sub(r"\s+#+\s*$", "", match.group(1).strip())
        base = github_slug(raw)
        count = counts.get(base, 0)
        anchors.add(base if count == 0 else f"{base}-{count}")
        counts[base] = count + 1
    return anchors


LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")
LINE_REF_RE = re.compile(
    r"(?<![\w/.-])(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:md|ya?ml|py|sh):\d+(?::\d+)?"
)


def check_links_and_line_refs(root: Path, files: list[Path]) -> list[str]:
    errors: list[str] = []
    for path in files:
        if path.suffix.lower() != ".md":
            continue
        text = strip_fenced_blocks(path.read_text(encoding="utf-8"))
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in LINK_RE.finditer(line):
                raw_target = match.group(1).strip()
                target = raw_target.split()[0].strip("<>")
                if not target or target.startswith("#"):
                    continue
                if re.match(r"^[a-z]+://", target, re.I) or target.startswith("mailto:"):
                    continue
                if any(ch in target for ch in "<>{}*"):
                    continue
                path_part, _, anchor = target.partition("#")
                path_part = unquote(path_part)
                target_path = (
                    (path.parent / path_part).resolve()
                    if path_part
                    else path.resolve()
                )
                if not target_path.exists():
                    errors.append(
                        f"{display(root, path)}:{lineno}: 引用的文件不存在「{target}」"
                    )
                    continue
                if anchor and target_path.is_file():
                    anchor_slug = github_slug(unquote(anchor))
                    if anchor_slug not in collect_anchors(target_path):
                        errors.append(
                            f"{display(root, path)}:{lineno}: 引用的章节锚点不存在「{target}」"
                        )
            for match in LINE_REF_RE.finditer(line):
                before = line[max(0, match.start() - 8) : match.start()]
                if "http://" in before or "https://" in before:
                    continue
                errors.append(
                    f"{display(root, path)}:{lineno}: 不要写易漂移的行号引用"
                    f"「{match.group(0)}」，改指章节标题或稳定锚点"
                )
    return errors


def first_table_column(text: str, heading: str) -> list[str]:
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == heading)
    except StopIteration:
        return []
    rows: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("#"):
            break
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells:
            continue
        first = cells[0]
        if not first or first in {"状态", "角色"}:
            continue
        if re.fullmatch(r"[-: ]+", first):
            continue
        rows.append(first)
    return rows


def check_statuses_and_roles(root: Path, files: list[Path], config: dict) -> list[str]:
    errors: list[str] = []
    workflow = root / "docs" / "workflow.md"
    if not workflow.is_file():
        return ["docs/workflow.md: 找不到，无法核对状态与角色表"]

    text = workflow.read_text(encoding="utf-8")
    expected_statuses = config.get("expected_statuses", [])
    expected_roles = config.get("expected_roles", [])

    actual_statuses = first_table_column(text, "## 八个状态与标准")
    if expected_statuses and actual_statuses != expected_statuses:
        errors.append(
            "docs/workflow.md: 八个状态表与预期不一致 "
            f"（实际：{actual_statuses}；预期：{expected_statuses}）"
        )

    actual_roles = first_table_column(text, "## 角色与职责")
    if expected_roles and actual_roles != expected_roles:
        errors.append(
            "docs/workflow.md: 角色表与预期不一致 "
            f"（实际：{actual_roles}；预期：{expected_roles}）"
        )

    allowed_statuses = set(expected_statuses)
    allowed_roles = set(expected_roles)
    status_like = re.compile(r"^(?:已\S{1,10}|待\S{1,10})$")
    role_like = re.compile(r"(?:总监|经理|工程师|QA)$|^(?:COO|owner)$")

    for path in files:
        if path.suffix.lower() not in {".md", ".yml", ".yaml"}:
            continue
        file_text = strip_fenced_blocks(path.read_text(encoding="utf-8"))
        for lineno, line in enumerate(file_text.splitlines(), 1):
            for match in re.finditer(r"`([^`\n]+)`", line):
                token = match.group(1).strip()
                if (
                    token not in allowed_statuses
                    and (token in expected_statuses or status_like.match(token))
                ):
                    errors.append(
                        f"{display(root, path)}:{lineno}: 未定义的状态名「{token}」"
                        "（应使用 docs/workflow.md 九个状态表中的名称）"
                    )
                if (
                    token not in allowed_roles
                    and (token in expected_roles or role_like.search(token))
                ):
                    errors.append(
                        f"{display(root, path)}:{lineno}: 未定义的角色名「{token}」"
                        "（应使用 docs/workflow.md 角色表中的名称）"
                    )
    return errors


def run_checks(root: Path) -> list[str]:
    config = load_config(root)
    files, errors = collect_files(root, config)
    errors += check_forbidden_phrases(root, files, config)
    errors += check_required_sections(root, config)
    errors += check_templates(root, config)
    errors += check_links_and_line_refs(root, files)
    errors += check_statuses_and_roles(root, files, config)
    return errors


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parent.parent
    errors = run_checks(root)
    if errors:
        for error in errors:
            print(f"[process-rules] {error}", file=sys.stderr)
        print(f"[process-rules] 发现 {len(errors)} 个问题", file=sys.stderr)
        return 1
    print("[process-rules] 流程规则自检通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
