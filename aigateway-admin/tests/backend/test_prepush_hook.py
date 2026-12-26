"""`.githooks/pre-push`：改动文件到检查项的路径判断。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
HOOK = REPO_ROOT / ".githooks" / "pre-push"


class PrePushScopeTests(unittest.TestCase):
    def run_hook(self, files: list[str]) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake_git = bin_dir / "git"
        fake_git.write_text(
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            '  "rev-parse --show-toplevel") printf "%s\\n" "$FAKE_REPO" ;;\n'
            '  "rev-parse --abbrev-ref @{upstream}") exit 1 ;;\n'
            '  "ls-files") printf "%s\\n" "$FAKE_FILES" ;;\n'
            '  *) echo "unexpected git: $*" >&2; exit 1 ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o755)
        scripts = root / "aigateway-admin" / "scripts"
        scripts.mkdir(parents=True)
        log = root / "checks.log"
        coverage = scripts / "coverage-backend.sh"
        coverage.write_text('echo backend >> "$FAKE_LOG"\n', encoding="utf-8")
        coverage.chmod(0o755)
        env = dict(os.environ)
        env.update(
            {
                "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                "FAKE_REPO": str(root),
                "FAKE_FILES": "\n".join(files),
                "FAKE_LOG": str(log),
            }
        )
        result = subprocess.run(
            ["bash", str(HOOK)],
            input="",
            text=True,
            capture_output=True,
            env=env,
            cwd=root,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def test_backend_tests_run_for_script_and_guard_changes(self) -> None:
        for changed in ("scripts/release.py", "scripts/sync_project_status.py", ".claude/hooks/guard.py"):
            with self.subTest(changed):
                self.assertIn("backend", self.run_hook([changed, "docs/workflow.md"]))

    def test_backend_tests_skip_for_docs_only(self) -> None:
        self.assertNotIn("backend", self.run_hook(["docs/workflow.md", "README.md"]))


if __name__ == "__main__":
    unittest.main()
