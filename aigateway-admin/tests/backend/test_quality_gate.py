"""scripts/quality_gate.py：质量门槛只升不降（基线不许变坏、实测不许变差、变好要收紧基线）。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GATE_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "quality_gate.py"
REPO_BASELINE = GATE_SCRIPT.with_name("quality-gate.conf")

_spec = importlib.util.spec_from_file_location("quality_gate", GATE_SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def write_temp_file(testcase: unittest.TestCase, name: str, text: str) -> Path:
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    path = Path(tmp.name) / name
    path.write_text(text, encoding="utf-8")
    return path


def oxlint_json(*entries) -> str:
    """entries 是 (规则名, 严重级别)：模拟 oxlint -f json 的输出。"""
    return json.dumps(
        {"diagnostics": [{"code": code, "severity": severity, "filename": "src/x.tsx"} for code, severity in entries]}
    )


class LoadBaselineTests(unittest.TestCase):
    def test_skips_comments_and_blank_lines(self) -> None:
        path = write_temp_file(self, "quality-gate.conf", "# 注释\n\nA_MIN=1\n  B_MAX = 2.5 \n")

        self.assertEqual(gate.load_baseline(str(path)), {"A_MIN": 1.0, "B_MAX": 2.5})

    def test_rejects_malformed_lines(self) -> None:
        cases = {
            "没有等号": "A_MIN",
            "键名不以 _MIN / _MAX 结尾": "FOO=1",
            "值不是数字": "A_MIN=很多",
            "负数": "A_MIN=-1",
            "同一个键出现两次": "A_MIN=1\nA_MIN=2",
        }
        for label, text in cases.items():
            with self.subTest(label):
                path = write_temp_file(self, "quality-gate.conf", text)

                with self.assertRaises(gate.InputError):
                    gate.load_baseline(str(path))


class CompareTests(unittest.TestCase):
    """compare(old, new)：基线文件从 old 改成 new，有没有变坏。"""

    OLD = {"A_MIN": 1, "B_MAX": 5}

    def test_identical_or_improved_passes(self) -> None:
        self.assertEqual(gate.compare(self.OLD, dict(self.OLD)), [])
        improved = {"A_MIN": 2, "B_MAX": 3, "C_MIN": 4}  # 下限提高、上限收紧、加了新门槛
        self.assertEqual(gate.compare(self.OLD, improved), [])

    def test_regression_is_reported_per_key(self) -> None:
        problems = gate.compare(self.OLD, {"A_MIN": 0, "B_MAX": 6, "C_MIN": 4})

        self.assertEqual(len(problems), 2)
        self.assertIn("A_MIN", problems[0])
        self.assertIn("B_MAX", problems[1])

    def test_removed_key_is_regression(self) -> None:
        problems = gate.compare(self.OLD, {"A_MIN": 1})

        self.assertEqual(len(problems), 1)
        self.assertIn("B_MAX", problems[0])


class JudgeTests(unittest.TestCase):
    """judge(key, baseline, measured)：实测值能不能过门。"""

    def test_min_gate_fails_only_below(self) -> None:
        self.assertEqual(len(gate.judge("A_MIN", 82, 81.9)), 1)
        self.assertEqual(gate.judge("A_MIN", 82, 82), [])
        self.assertEqual(gate.judge("A_MIN", 82, 83.4), [])

    def test_max_gate_fails_above_and_when_improved(self) -> None:
        self.assertEqual(len(gate.judge("A_MAX", 98, 99)), 1)
        self.assertEqual(gate.judge("A_MAX", 98, 98), [])

        problems = gate.judge("A_MAX", 98, 95)  # 变好了：必须把基线一起收紧
        self.assertEqual(len(problems), 1)
        self.assertIn("95", problems[0])


class LintReportTests(unittest.TestCase):
    def test_lint_key_normalizes_rule_name(self) -> None:
        self.assertEqual(gate.lint_key("react(set-state-in-effect)"), "LINT_REACT_SET_STATE_IN_EFFECT_MAX")
        self.assertEqual(gate.lint_key("react-hooks(exhaustive-deps)"), "LINT_REACT_HOOKS_EXHAUSTIVE_DEPS_MAX")
        self.assertEqual(gate.lint_key("eslint/no-unused-vars"), "LINT_ESLINT_NO_UNUSED_VARS_MAX")

    def test_counts_per_rule_and_unknown_rules_start_at_zero(self) -> None:
        report = oxlint_json(
            ("react(set-state-in-effect)", "warning"),
            ("react(set-state-in-effect)", "warning"),
            ("eslint(no-unused-vars)", "warning"),
        )
        baseline = {"LINT_REACT_SET_STATE_IN_EFFECT_MAX": 2}

        problems, total = gate.lint_report(report, baseline)

        self.assertEqual(total, 3)
        self.assertEqual(len(problems), 1)  # 没列进基线的规则：一条都不许有
        self.assertIn("LINT_ESLINT_NO_UNUSED_VARS_MAX", problems[0])
        self.assertIn("eslint(no-unused-vars)", problems[0])  # 提示里带上规则名，才知道去 npm run lint 里找什么

    def test_errors_fail_regardless_of_baseline(self) -> None:
        problems, _ = gate.lint_report(oxlint_json(("react/rules-of-hooks", "error")), {})

        self.assertEqual(len(problems), 1)
        self.assertIn("error", problems[0])

    def test_improvement_must_be_locked_in(self) -> None:
        problems, _ = gate.lint_report(oxlint_json(("react(purity)", "warning")), {"LINT_REACT_PURITY_MAX": 5})

        self.assertEqual(len(problems), 1)
        self.assertIn("LINT_REACT_PURITY_MAX", problems[0])

    def test_unreadable_output_is_input_error(self) -> None:
        for text in ["", "不是 JSON", json.dumps({"diagnostics": {}}), json.dumps([1, 2])]:
            with self.subTest(text=text):
                with self.assertRaises(gate.InputError):
                    gate.lint_report(text, {})


def cargo_message(level: str, code: str) -> str:
    """模拟 cargo --message-format=json 里的一条 compiler-message。"""
    return json.dumps(
        {
            "reason": "compiler-message",
            "message": {"level": level, "code": {"code": code}, "rendered": f"{level}: {code} 的位置"},
        }
    )


def cargo_finished(success: bool = True) -> str:
    return json.dumps({"reason": "build-finished", "success": success})


CARGO_NOISE = json.dumps({"reason": "compiler-artifact", "target": {"name": "ai-gateway-passthrough"}})


class ClippyReportTests(unittest.TestCase):
    def test_clippy_key_strips_namespace(self) -> None:
        self.assertEqual(gate.clippy_key("clippy::unwrap_used"), "CLIPPY_UNWRAP_USED_MAX")
        self.assertEqual(gate.clippy_key("clippy::expect_used"), "CLIPPY_EXPECT_USED_MAX")
        self.assertEqual(gate.clippy_key("unused_variables"), "CLIPPY_UNUSED_VARIABLES_MAX")

    def test_counts_by_lint_and_unknown_lints_start_at_zero(self) -> None:
        stream = "\n".join(
            [
                CARGO_NOISE,
                cargo_message("warning", "clippy::unwrap_used"),
                cargo_message("warning", "clippy::unwrap_used"),
                cargo_message("warning", "clippy::expect_used"),
                cargo_message("warning", "unused_variables"),
                cargo_finished(),
            ]
        )
        baseline = {"CLIPPY_UNWRAP_USED_MAX": 2, "CLIPPY_EXPECT_USED_MAX": 1}

        problems, total = gate.clippy_report(stream, baseline)

        self.assertEqual(total, 4)
        self.assertEqual(len(problems), 1)  # 没列进基线的 lint：一条都不许有
        self.assertIn("CLIPPY_UNUSED_VARIABLES_MAX", problems[0])

    def test_compiler_error_fails_and_shows_location(self) -> None:
        stream = "\n".join([cargo_message("error", "clippy::needless_borrow"), cargo_finished(success=False)])

        problems, _ = gate.clippy_report(stream, {})

        self.assertEqual(len(problems), 2)  # 编译错误 + 构建失败
        self.assertIn("needless_borrow 的位置", problems[0])

    def test_missing_build_finished_is_input_error(self) -> None:
        """cargo 中途退出时不能当成「零条告警」放过去。"""
        for text in ["", CARGO_NOISE, cargo_message("warning", "clippy::unwrap_used")]:
            with self.subTest(text=text[:40]):
                with self.assertRaises(gate.InputError):
                    gate.clippy_report(text, {})

    def test_unreadable_line_is_input_error(self) -> None:
        with self.assertRaises(gate.InputError):
            gate.clippy_report("\n".join(["不是 JSON", cargo_finished()]), {})


class CliTests(unittest.TestCase):
    def run_gate(self, *args: str, stdin: str = "", baseline: Path | None = None):
        command = [sys.executable, str(GATE_SCRIPT)]
        if baseline is not None:
            command += ["--baseline", str(baseline)]
        return subprocess.run(command + list(args), input=stdin, capture_output=True, text=True)

    def test_compare_exit_codes(self) -> None:
        old = write_temp_file(self, "old.env", "A_MIN=1\nB_MAX=5\n")
        improved = write_temp_file(self, "improved.env", "A_MIN=2\nB_MAX=5\n")
        regressed = write_temp_file(self, "regressed.env", "A_MIN=0\nB_MAX=5\n")

        self.assertEqual(self.run_gate("compare", str(old), str(improved)).returncode, 0)

        result = self.run_gate("compare", str(old), str(regressed))
        self.assertEqual(result.returncode, 1)
        self.assertIn("A_MIN", result.stderr)

    def test_check_reads_baseline(self) -> None:
        baseline = write_temp_file(self, "quality-gate.conf", "A_MIN=82\nB_MAX=98\n")

        passed = self.run_gate("check", "A_MIN", "90", "B_MAX", "98", baseline=baseline)
        self.assertEqual(passed.returncode, 0)
        self.assertIn("实测 90", passed.stdout)

        failed = self.run_gate("check", "A_MIN", "80", baseline=baseline)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("A_MIN", failed.stderr)

        missing = self.run_gate("check", "MISSING_MIN", "1", baseline=baseline)
        self.assertEqual(missing.returncode, 2)

    def test_lint_reads_stdin(self) -> None:
        baseline = write_temp_file(self, "quality-gate.conf", "LINT_REACT_PURITY_MAX=1\n")
        at_baseline = oxlint_json(("react(purity)", "warning"))
        over_baseline = oxlint_json(("react(purity)", "warning"), ("react(purity)", "warning"))

        self.assertEqual(self.run_gate("lint", stdin=at_baseline, baseline=baseline).returncode, 0)

        result = self.run_gate("lint", stdin=over_baseline, baseline=baseline)
        self.assertEqual(result.returncode, 1)
        self.assertIn("LINT_REACT_PURITY_MAX", result.stderr)

        self.assertEqual(self.run_gate("lint", stdin="不是 JSON", baseline=baseline).returncode, 2)

    def test_compare_rejects_empty_old_baseline(self) -> None:
        """取错了 main 上的基线文件（空的、只有注释）不能当成「没有旧门槛」放过去。"""
        for text in ["", "# 只有注释\n"]:
            with self.subTest(text=text):
                empty = write_temp_file(self, "old.conf", text)
                new = write_temp_file(self, "new.conf", "A_MIN=1\n")

                result = self.run_gate("compare", str(empty), str(new))

                self.assertEqual(result.returncode, 2)
                self.assertIn("一个门槛都没有", result.stderr)

    def test_clippy_reads_stdin(self) -> None:
        baseline = write_temp_file(self, "quality-gate.conf", "CLIPPY_UNWRAP_USED_MAX=2\n")
        at_baseline = "\n".join([cargo_message("warning", "clippy::unwrap_used")] * 2 + [cargo_finished()])
        over_baseline = "\n".join([cargo_message("warning", "clippy::unwrap_used")] * 3 + [cargo_finished()])

        self.assertEqual(self.run_gate("clippy", stdin=at_baseline, baseline=baseline).returncode, 0)

        result = self.run_gate("clippy", stdin=over_baseline, baseline=baseline)
        self.assertEqual(result.returncode, 1)
        self.assertIn("CLIPPY_UNWRAP_USED_MAX", result.stderr)

        self.assertEqual(self.run_gate("clippy", stdin="", baseline=baseline).returncode, 2)


class RepoBaselineTests(unittest.TestCase):
    def test_repo_baseline_loads_and_gates_both_sides(self) -> None:
        baseline = gate.load_baseline(str(REPO_BASELINE))

        self.assertGreaterEqual(baseline["BACKEND_COVERAGE_MIN"], 82)
        self.assertGreaterEqual(baseline["GATEWAY_COVERAGE_MIN"], 82)
        self.assertTrue(any(key.startswith("LINT_") for key in baseline))
        self.assertEqual(baseline["CLIPPY_UNWRAP_USED_MAX"], 0)  # 网关非测试代码里不许出现 unwrap()
        self.assertLessEqual(baseline["CLIPPY_EXPECT_USED_MAX"], 30)


if __name__ == "__main__":
    unittest.main()
