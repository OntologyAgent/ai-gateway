#!/usr/bin/env python3
"""check-process-rules.py 的自测。"""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "check-process-rules.py"
SPEC = importlib.util.spec_from_file_location("check_process_rules", SCRIPT)
assert SPEC and SPEC.loader
RULES = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RULES)


class ProcessRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_forbidden_phrase(self) -> None:
        bad = self.write("docs/rules.md", "由 COO 派单执行\n")
        errors = RULES.check_forbidden_phrases(
            self.root, [bad], {"forbidden_phrases": ["COO 派单"]}
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("COO 派单", errors[0])

        good = self.write("docs/good.md", "把合并证据交给 COO 留痕\n")
        errors = RULES.check_forbidden_phrases(
            self.root, [good], {"forbidden_phrases": ["COO 派单"]}
        )
        self.assertEqual(errors, [])

    def test_required_sections_and_templates(self) -> None:
        self.write("docs/rules.md", "# 规则\n\n## 已有章节\n")
        errors = RULES.check_required_sections(
            self.root, {"required_sections": {"docs/rules.md": ["## 已有章节", "## 缺少章节"]}}
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("## 缺少章节", errors[0])

        self.write(
            ".github/ISSUE_TEMPLATE/feature.yml",
            "body:\n  - type: textarea\n    id: source\n",
        )
        self.write(".github/pull_request_template.md", "## 做了什么\n")
        errors = RULES.check_templates(
            self.root,
            {
                "issue_template_sections": {"feature.yml": ["source", "acceptance"]},
                "pull_request_template_sections": ["## 做了什么", "## 对齐评审"],
            },
        )
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("acceptance" in error for error in errors))
        self.assertTrue(any("对齐评审" in error for error in errors))

    def test_links_anchors_and_line_refs(self) -> None:
        self.write("docs/target.md", "# 章节一\n\n## 小节二\n")
        good = self.write(
            "docs/rules.md",
            "[目标](target.md)\n[锚点](target.md#小节二)\n",
        )
        self.assertEqual(RULES.check_links_and_line_refs(self.root, [good]), [])

        broken = self.write(
            "docs/broken.md",
            "[缺失](missing.md)\n[错锚点](target.md#不存在)\n见 `docs/target.md:12`\n",
        )
        errors = RULES.check_links_and_line_refs(self.root, [broken])
        self.assertEqual(len(errors), 3)
        self.assertTrue(any("引用的文件不存在" in error for error in errors))
        self.assertTrue(any("章节锚点不存在" in error for error in errors))
        self.assertTrue(any("行号引用" in error for error in errors))

    def test_statuses_and_roles(self) -> None:
        workflow = self.write(
            "docs/workflow.md",
            "# 流程\n\n## 角色与职责\n\n| 角色 | 负责 |\n| --- | --- |\n| COO | 状态留痕 |\n| owner | 确认 |\n\n"
            "## 九个状态与标准\n\n| 状态 | 说明 |\n| --- | --- |\n| 规划中 | 新议题 |\n| 已发布 | 完成 |\n",
        )
        rules = self.write(
            "docs/rules.md",
            "使用 `已发布`、`规划中` 和 `COO`。\n错误写法：`已验收`、`测试经理`。\n",
        )
        config = {
            "expected_statuses": ["规划中", "已发布"],
            "expected_roles": ["COO", "owner"],
        }
        errors = RULES.check_statuses_and_roles(
            self.root, [workflow, rules], config
        )
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("已验收" in error for error in errors))
        self.assertTrue(any("测试经理" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
