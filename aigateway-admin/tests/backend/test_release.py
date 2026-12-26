"""scripts/release.py：升版本号、同步各处并给 CHANGELOG.md 开新版本段。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RELEASE_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "release.py"

_spec = importlib.util.spec_from_file_location("release", RELEASE_SCRIPT)
assert _spec is not None and _spec.loader is not None
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)


def make_repo(testcase: unittest.TestCase, version: str = "1.6.7") -> Path:
    """造一份最小仓库，文件形状和真实仓库一致。"""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    (root / "gateway").mkdir()
    (root / "aigateway-admin").mkdir()
    (root / "gateway" / "Cargo.toml").write_text(
        '[package]\nname = "ai-gateway-passthrough"\n'
        f'version = "{version}"\nedition = "2021"\nrust-version = "1.94"\n\n'
        '[dependencies]\nserde_json = "=1.0.157"\n',
        encoding="utf-8",
    )
    (root / "gateway" / "Cargo.lock").write_text(
        'version = 4\n\n[[package]]\nname = "ai-gateway-passthrough"\n'
        f'version = "{version}"\ndependencies = [\n "serde_json",\n]\n\n'
        '[[package]]\nname = "serde_json"\nversion = "1.0.157"\n',
        encoding="utf-8",
    )
    (root / "aigateway-admin" / "package.json").write_text(
        '{\n  "name": "aigateway-admin",\n'
        f'  "version": "{version}",\n  "private": true,\n'
        '  "dependencies": {\n    "react": "^19.0.0"\n  }\n}\n',
        encoding="utf-8",
    )
    (root / "aigateway-admin" / "package-lock.json").write_text(
        '{\n  "name": "aigateway-admin",\n'
        f'  "version": "{version}",\n  "lockfileVersion": 3,\n  "packages": {{\n'
        f'    "": {{\n      "name": "aigateway-admin",\n      "version": "{version}",\n'
        '      "dependencies": {\n        "react": "^19.0.0"\n      }\n    },\n'
        '    "node_modules/react": {\n      "version": "19.0.0"\n    }\n  }\n}\n',
        encoding="utf-8",
    )
    (root / "compose.prod.yaml").write_text(
        "services:\n  gateway:\n"
        f"    image: ai-gateway-passthrough:v{version}\n"
        "  admin:\n"
        f"    image: aigateway-admin:v{version}\n",
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(
        "# 更新记录\n\n## [Unreleased]\n\n- 新功能一条。\n\n"
        f"## [{version}] - 2026-12-24\n\n- 上一版。\n",
        encoding="utf-8",
    )
    return root


class BumpTests(unittest.TestCase):
    def test_updates_all_version_sources_and_changelog(self) -> None:
        root = make_repo(self)

        changed = release.bump(root, "1.7.0", "2026-12-25")

        self.assertEqual(
            changed,
            [
                "gateway/Cargo.toml",
                "gateway/Cargo.lock",
                "aigateway-admin/package.json",
                "aigateway-admin/package-lock.json",
                "compose.prod.yaml",
                "CHANGELOG.md",
            ],
        )
        self.assertIn('version = "1.7.0"', (root / "gateway/Cargo.toml").read_text(encoding="utf-8"))
        cargo_lock = (root / "gateway" / "Cargo.lock").read_text(encoding="utf-8")
        self.assertIn('name = "ai-gateway-passthrough"\nversion = "1.7.0"', cargo_lock)
        self.assertIn('name = "serde_json"\nversion = "1.0.157"', cargo_lock)
        package = json.loads((root / "aigateway-admin" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["version"], "1.7.0")
        lock = json.loads((root / "aigateway-admin" / "package-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["version"], "1.7.0")
        self.assertEqual(lock["packages"][""]["version"], "1.7.0")
        self.assertEqual(lock["packages"]["node_modules/react"]["version"], "19.0.0")
        compose = (root / "compose.prod.yaml").read_text(encoding="utf-8")
        self.assertIn("image: ai-gateway-passthrough:v1.7.0", compose)
        self.assertIn("image: aigateway-admin:v1.7.0", compose)
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(
            "## [Unreleased]\n\n## [1.7.0] - 2026-12-25\n\n- 新功能一条。\n\n"
            "## [1.6.7] - 2026-12-24\n",
            changelog,
        )

    def test_rejects_bad_version_and_bad_date_without_touching_files(self) -> None:
        cases = {
            "带 v 前缀": ("v1.7.0", "2026-12-25", release.InputError),
            "少一段": ("1.7", "2026-12-25", release.InputError),
            "非数字": ("1.x.0", "2026-12-25", release.InputError),
            "日期格式不对": ("1.7.0", "2026/12/25", release.InputError),
            "日期不存在": ("1.7.0", "2026-02-30", release.InputError),
        }
        for label, (version, date, error) in cases.items():
            with self.subTest(label):
                root = make_repo(self)
                before = (root / "gateway" / "Cargo.toml").read_text(encoding="utf-8")

                with self.assertRaises(error):
                    release.bump(root, version, date)

                self.assertEqual((root / "gateway" / "Cargo.toml").read_text(encoding="utf-8"), before)

    def test_rejects_existing_version_and_missing_anchor(self) -> None:
        root = make_repo(self)
        with self.assertRaises(release.InputError):
            release.bump(root, "1.6.7", "2026-12-25")

        root = make_repo(self)
        changelog = root / "CHANGELOG.md"
        changelog.write_text("# 更新记录\n\n## [1.6.7] - 2026-12-24\n", encoding="utf-8")
        with self.assertRaises(release.InputError):
            release.bump(root, "1.7.0", "2026-12-25")

    def test_rejects_missing_file(self) -> None:
        root = make_repo(self)
        (root / "compose.prod.yaml").unlink()

        with self.assertRaises(release.InputError):
            release.bump(root, "1.7.0", "2026-12-25")

    def test_is_atomic_when_a_later_file_is_malformed(self) -> None:
        root = make_repo(self)
        (root / "compose.prod.yaml").write_text("services: {}\n", encoding="utf-8")
        before = (root / "gateway" / "Cargo.toml").read_text(encoding="utf-8")

        with self.assertRaises(release.InputError):
            release.bump(root, "1.7.0", "2026-12-25")

        self.assertEqual((root / "gateway" / "Cargo.toml").read_text(encoding="utf-8"), before)


class CliTests(unittest.TestCase):
    def test_cli_bumps_and_exits_zero(self) -> None:
        root = make_repo(self)

        result = subprocess.run(
            [sys.executable, str(RELEASE_SCRIPT), "1.7.0", "--date", "2026-12-25", "--root", str(root)],
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1.7.0", result.stdout)
        self.assertIn('version = "1.7.0"', (root / "gateway" / "Cargo.toml").read_text(encoding="utf-8"))

    def test_cli_reports_input_error_with_exit_code_2(self) -> None:
        root = make_repo(self)

        result = subprocess.run(
            [sys.executable, str(RELEASE_SCRIPT), "bad", "--root", str(root)],
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("[release]", result.stderr)
