#!/usr/bin/env python3
"""check-ac-coverage.py 自测。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "check-ac-coverage.py"
SPEC = importlib.util.spec_from_file_location("check_ac_coverage", SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


GOOD_PLAN = """# 测试方案

### 基本信息

- 关联议题：#123

### 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | test_login_ok | 自动化单测 | RED 失败 | 无 |
| AC-2 | 无（人工） | 接口验证 | 复现失败 | FM-02 路径 |

### 人工验收步骤

- AC-3 在步骤里提到但覆盖表缺失
"""


class AcCoverageTests(unittest.TestCase):
    def test_extract_ac_ids_dedup_and_sort(self) -> None:
        body = "- AC-2 做某事\n### AC-1\n- [ ] AC-2 重复\n"
        self.assertEqual(MOD.extract_ac_ids(body), ["AC-1", "AC-2"])

    def test_extract_issue_numbers(self) -> None:
        body = "Closes #101\nrefs #102\nFixes #101\n"
        self.assertEqual(MOD.extract_issue_numbers(body), [101, 102])

    def test_coverage_full_title_passes(self) -> None:
        plan = GOOD_PLAN.replace("### 逐条 AC 覆盖", "### 逐条验收条件（AC）覆盖").replace(
            "| AC-2 | 无（人工） | 接口验证 | 复现失败 | FM-02 路径 |",
            "| AC-2 | 无（人工） | 接口验证 | 复现失败 | FM-02 路径 |\n| AC-3 | test_x | 自动化单测 | RED | 无 |",
        )
        body = "AC-1 说明\nAC-2 说明\nAC-3 说明\n"
        self.assertEqual(MOD.check_coverage(body, plan), [])

    def test_full_coverage_passes(self) -> None:
        plan = GOOD_PLAN.replace(
            "| AC-2 | 无（人工） | 接口验证 | 复现失败 | FM-02 路径 |",
            "| AC-2 | 无（人工） | 接口验证 | 复现失败 | FM-02 路径 |\n| AC-3 | test_x | 自动化单测 | RED | 无 |",
        )
        body = "AC-1 说明\nAC-2 说明\nAC-3 说明\n"
        self.assertEqual(MOD.check_coverage(body, plan), [])

    def test_missing_ac_in_coverage_table_fails_even_if_mentioned_elsewhere(self) -> None:
        body = "AC-1 说明\nAC-2 说明\nAC-3 说明\n"
        errors = MOD.check_coverage(body, GOOD_PLAN)
        self.assertTrue(any("AC-3" in e for e in errors), errors)

    def test_missing_coverage_section_fails(self) -> None:
        plan = GOOD_PLAN.replace("### 逐条 AC 覆盖", "### 其他小节")
        errors = MOD.check_coverage("AC-1 说明\n", plan)
        self.assertTrue(any("缺少" in e for e in errors), errors)

    def test_placeholder_coverage_fails(self) -> None:
        plan = GOOD_PLAN.replace("test_login_ok | 自动化单测 | RED 失败", " |  | ")
        body = "AC-1 说明\nAC-2 说明\n"
        errors = MOD.check_coverage(body, plan)
        self.assertTrue(any("AC-1" in e for e in errors), errors)

    def test_touches_product_code(self) -> None:
        self.assertTrue(MOD.touches_product_code(["docs/workflow.md", "gateway/src/main.rs"]))
        self.assertTrue(MOD.touches_product_code(["aigateway-admin/server/main.py"]))
        self.assertFalse(MOD.touches_product_code(["docs/workflow.md", "scripts/check-ac-coverage.py", "orca.yaml"]))

    def test_tests_only_files_are_not_product_code(self) -> None:
        # PR #489 仅改测试：Rust 模块内测试与集成测试目录
        self.assertFalse(
            MOD.touches_product_code(["gateway/src/migrate/tests.rs", "gateway/tests/migrate.rs"])
        )
        self.assertFalse(MOD.touches_product_code(["gateway/src/admin_apply/tests/agent_write_tests.rs"]))
        self.assertFalse(MOD.touches_product_code(["gateway/src/usage/foo_tests.rs"]))

    def test_product_code_with_test_files_still_counts(self) -> None:
        self.assertTrue(
            MOD.touches_product_code(["gateway/src/migrate/tests.rs", "gateway/src/migrate.rs"])
        )

    def test_no_ac_in_issue_fails(self) -> None:
        errors = MOD.check_coverage("只有描述没有编号", GOOD_PLAN)
        self.assertEqual(len(errors), 1)


def run_pr_main(pr_payload: dict, issue_payloads: dict[int, dict] | None = None):
    issue_payloads = issue_payloads or {}
    calls: list[list[str]] = []

    def fake_run_gh(args: list[str]) -> str:
        calls.append(args)
        if args[:2] == ["pr", "view"]:
            return json.dumps(pr_payload)
        if args[:2] == ["issue", "view"]:
            return json.dumps(issue_payloads[int(args[2])])
        raise AssertionError(f"unexpected gh args: {args}")

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(MOD, "run_gh", fake_run_gh), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = MOD.main(["--pr", "999", "--repo", "OntologyAgent/ai-gateway"])
    return code, out.getvalue(), err.getvalue(), calls


class DependencyUpgradePrTests(unittest.TestCase):
    # PR #511 元数据：app/dependabot 作者 + dependencies 标签 + 只改 Cargo 依赖
    PR_511 = {
        "author": {"is_bot": True, "login": "app/dependabot"},
        "labels": [{"name": "dependencies"}, {"name": "rust"}],
        "state": "OPEN",
        "files": [{"path": "gateway/Cargo.lock"}, {"path": "gateway/Cargo.toml"}],
        "body": "Bumps the cargo group in /gateway with 3 updates: tokio, tracing and tracing-subscriber.",
    }
    PRODUCT_PR = {
        "author": {"is_bot": False, "login": "luofisher"},
        "labels": [],
        "state": "OPEN",
        "files": [{"path": "gateway/src/main.rs"}],
        "body": "普通产品改动说明",
    }

    def test_is_dependency_upgrade_pr(self) -> None:
        self.assertTrue(MOD.is_dependency_upgrade_pr({"author": {"login": "dependabot[bot]"}, "labels": []}))
        self.assertTrue(MOD.is_dependency_upgrade_pr({"author": {"login": "app/dependabot"}, "labels": []}))
        self.assertTrue(
            MOD.is_dependency_upgrade_pr({"author": {"login": "someone"}, "labels": [{"name": "dependencies"}]})
        )
        self.assertFalse(MOD.is_dependency_upgrade_pr({"author": {"login": "someone"}, "labels": [{"name": "rust"}]}))
        self.assertFalse(MOD.is_dependency_upgrade_pr({}))

    def test_pr_511_dependabot_skips_and_exits_zero(self) -> None:
        code, out, err, calls = run_pr_main(self.PR_511)
        self.assertEqual(code, 0, err)
        self.assertIn("依赖升级", out)
        self.assertEqual(calls, [["pr", "view", "999", "-R", "OntologyAgent/ai-gateway", "--json", "body,state,files,author,labels"]])

    def test_dependabot_author_without_label_skips(self) -> None:
        payload = dict(self.PRODUCT_PR, author={"is_bot": True, "login": "dependabot[bot]"})
        code, out, _, _ = run_pr_main(payload)
        self.assertEqual(code, 0)
        self.assertIn("跳过", out)

    def test_dependencies_label_without_bot_author_skips(self) -> None:
        payload = dict(self.PRODUCT_PR, labels=[{"name": "dependencies"}])
        code, out, _, _ = run_pr_main(payload)
        self.assertEqual(code, 0)
        self.assertIn("跳过", out)

    def test_normal_product_pr_without_issue_still_fails(self) -> None:
        code, _, err, _ = run_pr_main(self.PRODUCT_PR)
        self.assertEqual(code, 1)
        self.assertIn("修改了产品代码，但正文未用 Closes/Fixes/Refs #编号 关联 Issue", err)

    def test_normal_pr_with_issue_still_checks_coverage(self) -> None:
        payload = dict(self.PRODUCT_PR, body="Refs #777")
        issue = {"title": "功能", "body": "AC-1 说明", "labels": []}
        code, _, err, calls = run_pr_main(payload, {777: issue})
        self.assertEqual(code, 1)
        self.assertIn("#777: 缺少测试方案文件", err)
        self.assertEqual(calls[1], ["issue", "view", "777", "-R", "OntologyAgent/ai-gateway", "--json", "title,body,labels"])


if __name__ == "__main__":
    unittest.main()
