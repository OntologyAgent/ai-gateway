"""`.claude/hooks/guard.py`：AGENTS.md 里几条硬规矩的 PreToolUse 拦截。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path

GUARD_SCRIPT = Path(__file__).resolve().parents[3] / ".claude" / "hooks" / "guard.py"
REPO_ROOT = GUARD_SCRIPT.parents[2]

_spec = importlib.util.spec_from_file_location("agent_guard", GUARD_SCRIPT)
assert _spec is not None and _spec.loader is not None
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

UAT_CREDENTIAL_READ = "grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env"


class BashGuardTests(unittest.TestCase):
    def test_allows_ordinary_commands(self) -> None:
        for command in ("git status", "scripts/build-images.sh test", "ls -la aigateway-admin/.local", 'grep -r "keys/" docs'):
            with self.subTest(command):
                self.assertIsNone(guard.bash_denial(command))

    def test_allows_sanctioned_uat_credential_read(self) -> None:
        for command in (
            UAT_CREDENTIAL_READ,
            'grep -E "^UAT_ADMIN_(LOGIN|PASSWORD)=" aigateway-admin/.local/test.env',
            f"  {UAT_CREDENTIAL_READ}\n",
        ):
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

    def test_denies_other_local_and_keys_reads(self) -> None:
        commands = (
            "cat aigateway-admin/.local/test.env",
            "source aigateway-admin/.local/test.env",
            "cp aigateway-admin/.local/test.env /tmp/",
            "grep UAT_ADMIN_PASSWORD aigateway-admin/.local/test.env",
            "grep -E '.*' aigateway-admin/.local/test.env",
            "grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/prod.env",
            "grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/env.sh",
            f"{UAT_CREDENTIAL_READ} && cat aigateway-admin/.local/prod.env",
            f"{UAT_CREDENTIAL_READ}; cat aigateway-admin/.local/env.sh",
            f"{UAT_CREDENTIAL_READ} | tee /tmp/out",
            f"{UAT_CREDENTIAL_READ} > /tmp/out",
            "cat aigateway-admin/.local/prod/data/db/gw-reg.db",
            "cat aigateway-admin/.local/db/gw-admin.db",
            "grep TOKEN aigateway-admin/.local/prod/data",
            "grep TOKEN aigateway-admin/.local/db",
            "cat keys/gw.db",
        )
        for command in commands:
            with self.subTest(command):
                self.assertIsNotNone(guard.bash_denial(command))

    def test_denies_other_grep_quotes_and_extra_options(self) -> None:
        commands = (
            'grep -E ".*" aigateway-admin/.local/test.env',
            "grep -E -B 20 '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env",
        )
        for command in commands:
            with self.subTest(command):
                self.assertIsNotNone(guard.bash_denial(command))


class ReadGuardTests(unittest.TestCase):
    def test_denies_local_and_keys_paths(self) -> None:
        for path in (
            str(REPO_ROOT / "aigateway-admin/.local/env.sh"),
            str(REPO_ROOT / "aigateway-admin/.local/prod.env"),
            str(REPO_ROOT / "aigateway-admin/.local/test.env"),
            str(REPO_ROOT / "aigateway-admin/.local/prod/data/db/gw-reg.db"),
            str(REPO_ROOT / "aigateway-admin/.local/db/gw-admin.db"),
            str(REPO_ROOT / "keys/gw.db"),
            "aigateway-admin/.local/env.sh",
            "aigateway-admin/.local/test.env",
            ".local/run/admin.log",
            ".local/db/gw-admin.db",
            "keys/gw.db",
        ):
            with self.subTest(path):
                self.assertIsNotNone(guard.read_denial(path))

    def test_allows_source_files_named_keys_and_outside_paths(self) -> None:
        paths = (
            str(REPO_ROOT / "aigateway-admin/src/pages/keys.tsx"),
            str(REPO_ROOT / "gateway/src/main.rs"),
            "/tmp/outside.txt",
            "relative/path.txt",
            "aigateway-admin/src/pages/keys.tsx",
        )
        for path in paths:
            with self.subTest(path):
                self.assertIsNone(guard.read_denial(path))


class HookEntryTests(unittest.TestCase):
    def run_hook(self, payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(GUARD_SCRIPT)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
        )

    def test_main_emits_deny_json_for_blocked_bash_and_reads(self) -> None:
        blocked = (
            {"tool_name": "Bash", "tool_input": {"command": "git commit --no-verify -m x"}},
            {"tool_name": "Bash", "tool_input": {"command": "cat aigateway-admin/.local/test.env"}},
            {"tool_name": "Bash", "tool_input": {"command": "cp aigateway-admin/.local/test.env /tmp/"}},
            {"tool_name": "Bash", "tool_input": {"command": "source aigateway-admin/.local/test.env"}},
            {"tool_name": "Bash", "tool_input": {"command": "grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/prod.env"}},
            {"tool_name": "Bash", "tool_input": {"command": "cat aigateway-admin/.local/prod/data/db/gw-reg.db"}},
            {"tool_name": "Bash", "tool_input": {"command": "cat aigateway-admin/.local/db/gw-admin.db"}},
            {"tool_name": "Read", "tool_input": {"file_path": str(REPO_ROOT / "aigateway-admin/.local/env.sh")}},
            {"tool_name": "Read", "tool_input": {"file_path": str(REPO_ROOT / "aigateway-admin/.local/test.env")}},
            {"tool_name": "Grep", "tool_input": {"pattern": "TOKEN", "path": "aigateway-admin/.local"}},
            {"tool_name": "Grep", "tool_input": {"pattern": "TOKEN", "path": "aigateway-admin/.local/prod/data"}},
            {"tool_name": "Glob", "tool_input": {"pattern": "**/*.db", "path": "keys"}},
            {"tool_name": "Glob", "tool_input": {"pattern": "**/*.db", "path": "aigateway-admin/.local/db"}},
        )
        for payload in blocked:
            with self.subTest(payload):
                result = self.run_hook(payload)
                self.assertEqual(result.returncode, 0)
                decision = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertEqual(decision["permissionDecision"], "deny")

    def test_main_allows_safe_calls(self) -> None:
        allowed = (
            {"tool_name": "Bash", "tool_input": {"command": "git status"}},
            {"tool_name": "Bash", "tool_input": {"command": UAT_CREDENTIAL_READ}},
            {"tool_name": "Read", "tool_input": {"file_path": str(REPO_ROOT / "gateway/src/main.rs")}},
            {"tool_name": "Grep", "tool_input": {"pattern": "fn main", "path": "gateway/src"}},
            {"tool_name": "Glob", "tool_input": {"pattern": "**/*.rs", "path": "gateway/src"}},
        )
        for payload in allowed:
            with self.subTest(payload):
                result = self.run_hook(payload)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_settings_wires_guard_for_all_hook_tools(self) -> None:
        settings = json.loads((REPO_ROOT / ".claude/settings.json").read_text(encoding="utf-8"))
        entries = settings["hooks"]["PreToolUse"]
        tools = {tool for entry in entries for tool in entry["matcher"].split("|")}
        self.assertTrue({"Bash", "Read", "Grep", "Glob"}.issubset(tools))
        commands = [hook["command"] for entry in entries for hook in entry["hooks"]]
        self.assertTrue(any(".claude/hooks/guard.py" in command for command in commands))


if __name__ == "__main__":
    unittest.main()
