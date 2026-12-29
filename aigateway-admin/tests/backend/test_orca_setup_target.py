"""新工作树 setup 的 Cargo target 隔离：每个工作树独立 target-dir，不共用主检出目录。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ORCA_YAML = REPO_ROOT / "orca.yaml"


def setup_hook() -> str:
    lines = ORCA_YAML.read_text(encoding="utf-8").splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == "setup: |":
            start = index + 1
            break
    if start is None:
        raise AssertionError("orca.yaml 缺少 setup 钩子")
    block: list[str] = []
    for line in lines[start:]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line[4:] if line.startswith("    ") else line)
    return "\n".join(block) + "\n"


class OrcaSetupCargoTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.main_repo = self.root / "main-checkout"
        cargo_dir = self.main_repo / "gateway" / ".cargo"
        cargo_dir.mkdir(parents=True)
        self.shared_target = self.root / "shared-target"
        self.shared_target.mkdir()
        (cargo_dir / "config.toml").write_text(
            f'[build]\ntarget-dir = "{self.shared_target}"\n', encoding="utf-8"
        )
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for cmd in ("npm", "uv", "cargo"):
            stub = self.bin / cmd
            stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)

    def prepare_worktree(self, name: str) -> Path:
        wt = self.root / name
        (wt / "scripts").mkdir(parents=True)
        hooks = wt / "scripts" / "install-hooks.sh"
        hooks.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        hooks.chmod(0o755)
        scripts = wt / "aigateway-admin" / "scripts"
        scripts.mkdir(parents=True)
        for script in ("dev-init-env.sh", "test-init-env.sh"):
            stub = scripts / script
            stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
        (wt / "gateway").mkdir(parents=True)
        return wt

    def run_setup(self, wt: Path) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            HOME=str(self.home),
            ORCA_WORKTREE_PATH=str(wt),
            ORCA_ROOT_PATH=str(self.main_repo),
            ORCA_WORKSPACE_NAME=wt.name,
            PATH=f"{self.bin}:{os.environ.get('PATH', '')}",
        )
        env.pop("AGW_CARGO_TARGET_ROOT", None)
        return subprocess.run(
            ["bash", "-c", setup_hook()],
            capture_output=True,
            text=True,
            env=env,
            cwd=wt,
        )

    def test_setup_isolates_cargo_target_per_worktree(self) -> None:
        wt_a = self.prepare_worktree("issue-901")
        wt_b = self.prepare_worktree("issue-902")

        res_a = self.run_setup(wt_a)
        res_b = self.run_setup(wt_b)

        self.assertEqual(res_a.returncode, 0, res_a.stdout + res_a.stderr)
        self.assertEqual(res_b.returncode, 0, res_b.stdout + res_b.stderr)

        target_a = self.home / "aigateway-target" / "issue-901"
        target_b = self.home / "aigateway-target" / "issue-902"
        self.assertTrue(target_a.is_dir())
        self.assertTrue(target_b.is_dir())
        self.assertNotEqual(target_a, target_b)

        cfg_a = (wt_a / "gateway" / ".cargo" / "config.toml").read_text(encoding="utf-8")
        self.assertIn(f'target-dir = "{target_a}"', cfg_a)
        self.assertNotIn(str(self.shared_target), cfg_a)
        self.assertEqual(cfg_a.count("[build]"), 1)

        link_a = wt_a / "gateway" / "target"
        self.assertTrue(link_a.is_symlink())
        self.assertEqual(Path(os.readlink(link_a)), target_a)
        # 主检出的共享 target 未被改动
        self.assertEqual(
            (self.main_repo / "gateway" / ".cargo" / "config.toml").read_text(encoding="utf-8"),
            f'[build]\ntarget-dir = "{self.shared_target}"\n',
        )

    def test_setup_is_idempotent_for_existing_target(self) -> None:
        wt = self.prepare_worktree("issue-903")
        self.assertEqual(self.run_setup(wt).returncode, 0)
        cfg_path = wt / "gateway" / ".cargo" / "config.toml"
        first = cfg_path.read_text(encoding="utf-8")

        self.assertEqual(self.run_setup(wt).returncode, 0)
        second = cfg_path.read_text(encoding="utf-8")
        self.assertEqual(first, second)
        self.assertEqual(second.count("[build]"), 1)
        self.assertEqual(
            (self.home / "aigateway-target" / "issue-903").is_dir(), True
        )


if __name__ == "__main__":
    unittest.main()
