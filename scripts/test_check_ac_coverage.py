#!/usr/bin/env python3
"""check-ac-coverage.py 自测。"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
