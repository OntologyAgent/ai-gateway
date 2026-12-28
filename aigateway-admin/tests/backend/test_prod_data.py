"""`scripts/prod-data.sh`：生产数据的备份与恢复（运维工程师调用的唯一入口）。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "prod-data.sh"


class ProdDataTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "prod" / "data"
        (self.data / "db").mkdir(parents=True)
        (self.data / "db" / "gw-admin.db").write_text("admin-db-v1", encoding="utf-8")
        (self.data / "db" / "gw-reg.db").write_text("reg-db-v1", encoding="utf-8")
        (self.data / "backups").mkdir()
        # 用假 docker 隔离本机状态：测试不依赖「生产此刻是否在跑」，由各用例自己声明
        self.fake_docker = self.root / "bin"
        self.fake_docker.mkdir()
        self.running_file = self.root / "running.txt"
        (self.running_file).write_text("", encoding="utf-8")
        (self.fake_docker / "docker").write_text(
            '#!/usr/bin/env bash\nexec cat "$FAKE_RUNNING"\n', encoding="utf-8"
        )
        (self.fake_docker / "docker").chmod(0o755)
        self.env = dict(
            os.environ,
            AGW_PROD_DIR=str(self.root / "prod"),
            FAKE_RUNNING=str(self.running_file),
            PATH=f"{self.fake_docker}:{os.environ.get('PATH', '')}",
        )

    def prod_is_running(self, *names: str) -> None:
        self.running_file.write_text("\n".join(names) + "\n", encoding="utf-8")

    def run_script(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=self.env, cwd=self.root
        )

    def backups(self) -> list[str]:
        parent = self.root / "prod"
        return sorted(p.name for p in parent.iterdir() if p.name.startswith("backup-"))

    def test_backup_copies_whole_data_dir_with_version_and_timestamp(self) -> None:
        result = self.run_script("backup", "v1.6.6")

        self.assertEqual(result.returncode, 0, result.stderr)
        names = self.backups()
        self.assertEqual(len(names), 1, names)
        self.assertRegex(names[0], r"^backup-v1\.6\.6-\d{8}-\d{6}$")
        copy = self.root / "prod" / names[0]
        self.assertEqual((copy / "db" / "gw-admin.db").read_text(encoding="utf-8"), "admin-db-v1")
        self.assertEqual((copy / "db" / "gw-reg.db").read_text(encoding="utf-8"), "reg-db-v1")
        self.assertTrue((copy / "backups").is_dir())
        # 原目录不动
        self.assertEqual((self.data / "db" / "gw-admin.db").read_text(encoding="utf-8"), "admin-db-v1")
        # 输出里报告备份名，供后续步骤引用
        self.assertIn(names[0], result.stdout)

    def test_backup_refuses_when_data_dir_missing(self) -> None:
        import shutil

        shutil.rmtree(self.data)

        result = self.run_script("backup", "v1.6.6")

        self.assertEqual(result.returncode, 2)
        self.assertIn("[prod-data]", result.stderr)

    def test_restore_puts_backup_back_and_keeps_current_as_failed(self) -> None:
        self.run_script("backup", "v1.6.6")
        name = self.backups()[0]
        # 模拟新版迁移后把库改了
        (self.data / "db" / "gw-admin.db").write_text("admin-db-v2-migrated", encoding="utf-8")

        result = self.run_script("restore", name)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.data / "db" / "gw-admin.db").read_text(encoding="utf-8"), "admin-db-v1")
        # 回滚前的那份数据留档，不直接丢
        failed = [p.name for p in (self.root / "prod").iterdir() if p.name.startswith("failed-")]
        self.assertEqual(len(failed), 1, failed)
        self.assertEqual(
            ((self.root / "prod" / failed[0]) / "db" / "gw-admin.db").read_text(encoding="utf-8"),
            "admin-db-v2-migrated",
        )

    def test_restore_refuses_unknown_backup_and_touches_nothing(self) -> None:
        result = self.run_script("restore", "backup-v9.9.9-20990101-000000")

        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.data / "db" / "gw-admin.db").read_text(encoding="utf-8"), "admin-db-v1")
        self.assertEqual(self.backups(), [])

    def test_restore_refuses_backup_name_that_escapes_prod_dir(self) -> None:
        (self.root / "evil").mkdir()
        (self.root / "evil" / "x").write_text("x", encoding="utf-8")

        result = self.run_script("restore", "../../evil")

        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.data / "db" / "gw-admin.db").read_text(encoding="utf-8"), "admin-db-v1")

    def test_restore_refuses_while_prod_containers_run(self) -> None:
        self.run_script("backup", "v1.6.6")
        name = self.backups()[0]
        self.prod_is_running("aigw-prod", "aigw-admin-test")

        result = self.run_script("restore", name)

        self.assertEqual(result.returncode, 2)
        self.assertIn("aigw-prod", result.stderr)
        # 不该碰生产数据，也不该留档
        self.assertEqual((self.data / "db" / "gw-admin.db").read_text(encoding="utf-8"), "admin-db-v1")
        self.assertEqual(
            [p.name for p in (self.root / "prod").iterdir() if p.name.startswith("failed-")], []
        )

    def test_backup_refuses_when_docker_is_unavailable(self) -> None:
        (self.fake_docker / "docker").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")

        result = self.run_script("backup", "v1.6.6")

        # docker 不可用 = 无法确认容器已停，按不安全处理，不默认放行
        self.assertEqual(result.returncode, 2)
        self.assertIn("docker 不可用", result.stderr)
        self.assertEqual(self.backups(), [])


if __name__ == "__main__":
    unittest.main()
