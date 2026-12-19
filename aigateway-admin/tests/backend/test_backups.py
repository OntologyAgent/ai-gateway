"""管理面备份清单模块单测（M0.7）。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from server.system import backups as backups


def make_bundle(root: Path, name: str, *, created_at: str = "2026-12-15T12:00:00Z", size: int = 3) -> Path:
    bundle = root / name
    bundle.mkdir(parents=True)
    (bundle / "registry.sqlite").write_bytes(b"x" * size)
    manifest = {
        "format_version": 1,
        "created_at": created_at,
        "stores": [
            {
                "name": "registry",
                "file": "registry.sqlite",
                "bytes": size,
                "sha256": "a" * 64,
                "method": "vacuum_into",
            }
        ],
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bundle


class BackupHelpersTests(unittest.TestCase):
    def test_backup_dirs_from_env(self):
        self.assertEqual(
            backups.backup_dirs_from_env("/data/gw-admin.db", "/backup/a" + os.pathsep + "/backup/b"),
            [Path("/backup/a"), Path("/backup/b")],
        )
        self.assertEqual(
            backups.backup_dirs_from_env("/data/gw-admin.db", ""),
            [Path("/data/backups")],
        )
        self.assertEqual(backups.backup_dirs_from_env("", ""), [Path(".local/db/backups")])

    def test_build_backup_args_only_includes_configured_databases(self):
        args = backups.build_backup_args(
            "/bin/gateway",
            [Path("/b1"), Path("/b2")],
            registry="/d/reg.db",
            keys="",
            usage="/d/usage.db",
            admin_db="/d/admin.db",
        )
        self.assertEqual(
            args,
            [
                "/bin/gateway",
                "admin",
                "backup",
                "--registry",
                "/d/reg.db",
                "--usage",
                "/d/usage.db",
                "--admin",
                "/d/admin.db",
                "--backup-dir",
                "/b1",
                "--backup-dir",
                "/b2",
            ],
        )

    def test_scan_merges_locations_and_reports_invalid_bundles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a"
            b = root / "b"
            make_bundle(a, "backup-20261215T120000Z")
            make_bundle(b, "backup-20261215T120000Z")
            make_bundle(a, "backup-20261214T120000Z", created_at="2026-12-14T12:00:00Z")
            # 快照大小与清单不一致：列表标记 invalid，但仍在
            bad = make_bundle(a, "backup-20261213T120000Z", created_at="2026-12-13T12:00:00Z")
            (bad / "registry.sqlite").write_bytes(b"too-long")
            # 不是备份目录（没有 manifest）应被忽略
            (a / "random-dir").mkdir()
            missing = root / "missing"
            payload = backups.scan_backup_dirs([a, b, missing])
            self.assertEqual(len(payload["dirs"]), 3)
            self.assertTrue(payload["dirs"][0]["exists"] and payload["dirs"][0]["readable"])
            self.assertFalse(payload["dirs"][2]["exists"])
            bundles = {item["name"]: item for item in payload["bundles"]}
            self.assertEqual(
                sorted(bundles),
                [
                    "backup-20261213T120000Z",
                    "backup-20261214T120000Z",
                    "backup-20261215T120000Z",
                ],
            )
            merged = bundles["backup-20261215T120000Z"]
            self.assertTrue(merged["valid"])
            self.assertEqual(len(merged["locations"]), 2)
            self.assertEqual(merged["total_bytes"], 3)
            self.assertEqual(payload["bundles"][0]["name"], "backup-20261215T120000Z")
            self.assertFalse(bundles["backup-20261213T120000Z"]["valid"])
            self.assertIn("大小", bundles["backup-20261213T120000Z"]["error"])

    def test_limit_and_malformed_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(5):
                make_bundle(root, f"backup-2026121{i}T120000Z", created_at=f"2026-12-1{i}T12:00:00Z")
            broken = root / "backup-20261220T120000Z"
            broken.mkdir()
            (broken / "manifest.json").write_text("{not json", encoding="utf-8")
            payload = backups.scan_backup_dirs([root], limit=10)
            by_name = {item["name"]: item for item in payload["bundles"]}
            self.assertEqual(len(by_name), 6)
            self.assertFalse(by_name["backup-20261220T120000Z"]["valid"])
            self.assertIn("JSON", by_name["backup-20261220T120000Z"]["error"])
            limited = backups.scan_backup_dirs([root], limit=3)
            self.assertEqual(len(limited["bundles"]), 3)


if __name__ == "__main__":
    unittest.main()
