"""`.claude/hooks/guard.py`：AGENTS.md 里几条硬规矩的 PreToolUse 拦截。"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

GUARD_SCRIPT = Path(__file__).resolve().parents[3] / ".claude" / "hooks" / "guard.py"
REPO_ROOT = GUARD_SCRIPT.parents[2]

_spec = importlib.util.spec_from_file_location("agent_guard", GUARD_SCRIPT)
assert _spec is not None and _spec.loader is not None
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


class BashGuardTests(unittest.TestCase):
    def test_allows_ordinary_commands(self) -> None:
        for command in ("git status", "scripts/build-images.sh test", "ls -la aigateway-admin/.local", 'grep -r "keys/" docs'):
            with self.subTest(command):
                self.assertIsNone(guard.bash_denial(command))

    def test_denies_skipping_hooks_and_shared_build_cleanup(self) -> None:
        for command in ("git commit --no-verify -m x", "git push --no-verify", "cd gateway && cargo clean"):
            with self.subTest(command):
                self.assertIsNotNone(guard.bash_denial(command))

    def test_denies_force_push_and_hard_reset(self) -> None:
        for command in ("git push --force origin main", "git push -f", "git push --force-with-lease", "git reset --hard HEAD~1"):
            with self.subTest(command):
                self.assertIsNotNone(guard.bash_denial(command))

    def test_denies_reading_local_secrets(self) -> None:
        commands = (
            "cat aigateway-admin/.local/env.sh",
            "source aigateway-admin/.local/prod.env",
            "cp .local/test.env /tmp/",
            "cat keys/gw.db",
            "cat ./keys/gw.db",
            'cat "keys/gw.db"',
        )
        for command in commands:
            with self.subTest(command):
                self.assertIsNotNone(guard.bash_denial(command))


class ReadGuardTests(unittest.TestCase):
    def test_denies_local_and_keys_paths(self) -> None:
        for path in (
            str(REPO_ROOT / "aigateway-admin/.local/env.sh"),
            str(REPO_ROOT / "aigateway-admin/.local/prod.env"),
            str(REPO_ROOT / "keys/gw.db"),
        ):
            with self.subTest(path):
                self.assertIsNotNone(guard.read_denial(path))

    def test_allows_source_files_named_keys_and_outside_paths(self) -> None:
        paths = (
            str(REPO_ROOT / "aigateway-admin/src/pages/keys.tsx"),
            str(REPO_ROOT / "gateway/src/main.rs"),
            "/tmp/outside.txt",
            "relative/path.txt",
        )
        for path in paths:
            with self.subTest(path):
                self.assertIsNone(guard.read_denial(path))


if __name__ == "__main__":
    unittest.main()
