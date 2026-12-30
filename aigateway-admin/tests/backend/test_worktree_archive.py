"""归档工作树时清理它启动的测试容器：只动本工作树启动的容器，不碰本机联调、生产和其他工作树。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
ADMIN_SCRIPTS = REPO_ROOT / "aigateway-admin" / "scripts"
ORCA_YAML = REPO_ROOT / "orca.yaml"
DOCS_ENV = REPO_ROOT / "docs" / "environments.md"

FAKE_DOCKER = """import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path(os.environ["FAKE_DOCKER_LOG"])
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")
state_path = Path(os.environ["FAKE_DOCKER_STATE"])


def load():
    return json.loads(state_path.read_text(encoding="utf-8"))


def save(state):
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def container_id(args):
    for arg in reversed(args):
        if not arg.startswith("-") and "/" not in arg and arg not in ("ps", "inspect", "stop", "rm"):
            return arg
    return ""


def main():
    if not args:
        return 2
    cmd = args[0]
    state = load()
    if cmd == "ps":
        show_all = "-a" in args or "-aq" in args
        project = None
        project_any = False
        for arg in args:
            if arg == "label=com.docker.compose.project":
                project_any = True
            marker = "label=com.docker.compose.project="
            if marker in arg:
                project = arg.split(marker, 1)[1]
        ids = []
        for c in state["containers"]:
            if project is not None and c["project"] != project:
                continue
            if project_any and not c.get("project"):
                continue
            if not show_all and c["status"] != "running":
                continue
            ids.append(c["id"])
        if ids:
            sys.stdout.write("\\n".join(ids) + "\\n")
        return 0
    if cmd == "inspect":
        cid = container_id(args)
        template = ""
        for index, arg in enumerate(args):
            if arg in ("--format", "-f") and index + 1 < len(args):
                template = args[index + 1]
        for c in state["containers"]:
            if c["id"] == cid:
                if '"com.docker.compose.project.working_dir"' in template:
                    sys.stdout.write(c.get("working_dir", "") + "\\n")
                elif '"com.docker.compose.project"' in template:
                    sys.stdout.write(c.get("project", "") + "\\n")
                else:
                    sys.stdout.write("\\n")
                return 0
        sys.stderr.write("No such container\\n")
        return 1
    if cmd == "stop":
        cid = container_id(args)
        for c in state["containers"]:
            if c["id"] == cid:
                c["status"] = "exited"
                save(state)
                return 0
        sys.stderr.write("No such container\\n")
        return 1
    if cmd == "rm":
        cid = container_id(args)
        target = next((c for c in state["containers"] if c["id"] == cid), None)
        if target is None:
            sys.stderr.write("No such container\\n")
            return 1
        if target["status"] == "running" and "-f" not in args and "--force" not in args:
            sys.stderr.write("You cannot remove a running container\\n")
            return 1
        state["containers"] = [c for c in state["containers"] if c["id"] != cid]
        save(state)
        return 0
    sys.stderr.write("unsupported docker command: " + " ".join(args) + "\\n")
    return 2


sys.exit(main())
"""


def archive_hook() -> str:
    lines = ORCA_YAML.read_text(encoding="utf-8").splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == "archive: |":
            start = index + 1
            break
    if start is None:
        raise AssertionError("orca.yaml 缺少 archive 钩子")
    block: list[str] = []
    for line in lines[start:]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line[4:] if line.startswith("    ") else line)
    return "\n".join(block) + "\n"


class WorktreeArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.docker_log = self.root / "docker.log"
        self.docker_state = self.root / "docker-state.json"
        self.docker_state.write_text(json.dumps({"containers": []}), encoding="utf-8")
        fake = self.bin / "docker"
        # 解释器路径可能带空格（比如主检出的 .venv 在 /Volumes/AI ToolsChain 下），不能直接写进 shebang
        fake_impl = self.root / "fake_docker.py"
        fake_impl.write_text(FAKE_DOCKER, encoding="utf-8")
        fake.write_text(
            '#!/usr/bin/env bash\nexec "$FAKE_DOCKER_PYTHON" "$FAKE_DOCKER_IMPL" "$@"\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
        self.env = dict(os.environ)
        self.env.update(
            {
                "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
                "FAKE_DOCKER_LOG": str(self.docker_log),
                "FAKE_DOCKER_STATE": str(self.docker_state),
                "FAKE_DOCKER_PYTHON": sys.executable,
                "FAKE_DOCKER_IMPL": str(fake_impl),
            }
        )

    def prepare_worktree(self, name: str) -> Path:
        wt = self.root / name
        scripts = wt / "aigateway-admin" / "scripts"
        scripts.mkdir(parents=True)
        for script in ("dev-stop.sh", "test-stop.sh"):
            source = ADMIN_SCRIPTS / script
            self.assertTrue(source.is_file(), f"缺少脚本：{source}")
            shutil.copy2(source, scripts / script)
        return wt

    def add_container(
        self,
        cid: str,
        *,
        project: str,
        working_dir: str,
        status: str = "running",
        ports: tuple[str, ...] = (),
    ) -> None:
        state = json.loads(self.docker_state.read_text(encoding="utf-8"))
        state["containers"].append(
            {
                "id": cid,
                "project": project,
                "working_dir": working_dir,
                "status": status,
                "ports": list(ports),
            }
        )
        self.docker_state.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def containers(self) -> list[dict[str, Any]]:
        return json.loads(self.docker_state.read_text(encoding="utf-8"))["containers"]

    def container_ids(self, *, project: str | None = None) -> set[str]:
        result = set()
        for c in self.containers():
            if project is not None and c["project"] != project:
                continue
            result.add(str(c["id"]))
        return result

    def running_ports(self) -> set[str]:
        ports: set[str] = set()
        for c in self.containers():
            if c["status"] == "running":
                ports.update(str(p) for p in c["ports"])
        return ports

    def docker_calls(self) -> list[list[str]]:
        if not self.docker_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.docker_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def start_dev_process(self, name: str) -> tuple[subprocess.Popen[bytes], Path]:
        # 模拟另一套检出（比如主检出或其他工作树）正在跑的本机联调：它有独立的 pid 文件与进程
        other = self.root / name
        run_dir = other / "aigateway-admin" / ".local" / "run"
        run_dir.mkdir(parents=True)
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(self._stop_process, proc)
        pid_file = run_dir / "gateway.pid"
        pid_file.write_text(str(proc.pid), encoding="utf-8")
        return proc, pid_file

    @staticmethod
    def _stop_process(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def archive(self, wt: Path, *, target_root: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.env, ORCA_WORKTREE_PATH=str(wt))
        if target_root is not None:
            env["AGW_CARGO_TARGET_ROOT"] = str(target_root)
        return subprocess.run(
            ["bash", "-c", archive_hook()],
            capture_output=True,
            text=True,
            env=env,
            cwd=wt,
        )

    def assert_alive(self, proc: subprocess.Popen[bytes]) -> None:
        self.assertIsNone(proc.poll(), "本机联调进程被停掉了")

    # AC-1：归档清理本工作树的测试容器并释放端口，本机联调进程不受影响
    def test_ac1_archive_removes_test_containers_and_keeps_local_dev_running(self) -> None:
        wt = self.prepare_worktree("worktree-a")
        self.add_container(
            "test-gw-a", project="aigateway-test", working_dir=str(wt), ports=("18081",)
        )
        self.add_container(
            "test-admin-a", project="aigateway-test", working_dir=str(wt), ports=("8790",)
        )
        dev, dev_pid = self.start_dev_process("main-checkout")

        result = self.archive(wt)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.container_ids(project="aigateway-test"), set())
        self.assertNotIn("18081", self.running_ports())
        self.assertNotIn("8790", self.running_ports())
        self.assert_alive(dev)
        self.assertEqual(dev_pid.read_text(encoding="utf-8"), str(dev.pid))

    # AC-2：归档清理本工作树的测试容器，生产容器不受影响
    def test_ac2_archive_removes_test_containers_and_keeps_prod_running(self) -> None:
        wt = self.prepare_worktree("worktree-a")
        self.add_container(
            "test-gw-a", project="aigateway-test", working_dir=str(wt), ports=("18081",)
        )
        self.add_container(
            "test-admin-a", project="aigateway-test", working_dir=str(wt), ports=("8790",)
        )
        prod_dir = str(self.root / "main-checkout")
        self.add_container(
            "prod-gw", project="aigateway-prod", working_dir=prod_dir, ports=("8080",)
        )
        self.add_container(
            "prod-admin", project="aigateway-prod", working_dir=prod_dir, ports=("8788",)
        )

        result = self.archive(wt)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.container_ids(project="aigateway-test"), set())
        self.assertEqual(self.container_ids(project="aigateway-prod"), {"prod-gw", "prod-admin"})
        self.assertIn("8080", self.running_ports())
        self.assertIn("8788", self.running_ports())
        self.assertNotIn("18081", self.running_ports())
        self.assertNotIn("8790", self.running_ports())

    # AC-3：没启动过测试环境时归档正常完成，不报错，本机联调不受影响
    def test_ac3_archive_without_test_env_succeeds_and_keeps_local_dev_running(self) -> None:
        wt = self.prepare_worktree("worktree-a")
        dev, _ = self.start_dev_process("main-checkout")

        result = self.archive(wt)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_alive(dev)
        self.assertEqual(self.container_ids(), set())
        calls = self.docker_calls()
        self.assertFalse(any(call[:1] in (["stop"], ["rm"]) for call in calls), calls)

    # AC-4：归档不启动测试环境的工作树时，另一个工作树的测试环境保持运行、端口与数据不变
    def test_ac4_archive_keeps_other_worktree_test_env_untouched(self) -> None:
        other = self.prepare_worktree("worktree-other")
        wt = self.prepare_worktree("worktree-a")
        self.add_container(
            "test-gw-other", project="aigateway-test", working_dir=str(other), ports=("18081",)
        )
        self.add_container(
            "test-admin-other", project="aigateway-test", working_dir=str(other), ports=("8790",)
        )
        other_data = other / "aigateway-admin" / ".local" / "test" / "data" / "db" / "gw-admin.db"
        other_data.parent.mkdir(parents=True)
        other_data.write_text("other-worktree-data", encoding="utf-8")

        result = self.archive(wt)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.container_ids(project="aigateway-test"), {"test-gw-other", "test-admin-other"}
        )
        running = {c["id"]: c["status"] for c in self.containers()}
        self.assertEqual(running["test-gw-other"], "running")
        self.assertEqual(running["test-admin-other"], "running")
        self.assertIn("18081", self.running_ports())
        self.assertIn("8790", self.running_ports())
        self.assertEqual(other_data.read_text(encoding="utf-8"), "other-worktree-data")
        calls = self.docker_calls()
        self.assertFalse(any(call[:1] in (["stop"], ["rm"]) for call in calls), calls)

    def test_archive_matches_worktree_through_symlink_path(self) -> None:
        wt = self.prepare_worktree("worktree-a")
        link = self.root / "worktree-link"
        link.symlink_to(wt)
        self.add_container(
            "test-gw-a", project="aigateway-test", working_dir=str(wt), ports=("18081",)
        )

        result = self.archive(link)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.container_ids(project="aigateway-test"), set())
        self.assertNotIn("18081", self.running_ports())

    def test_archive_removes_only_own_cargo_target_subdir(self) -> None:
        wt = self.prepare_worktree("issue-910")
        target_root = self.root / "target-root"
        own_target = target_root / "issue-910"
        other_target = target_root / "issue-911"
        own_target.mkdir(parents=True)
        other_target.mkdir(parents=True)
        (own_target / "bin").write_text("own", encoding="utf-8")
        (other_target / "bin").write_text("other", encoding="utf-8")
        (wt / "gateway").mkdir(parents=True)
        (wt / "gateway" / "target").symlink_to(own_target)

        result = self.archive(wt, target_root=target_root)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(own_target.exists())
        self.assertTrue(other_target.exists())
        self.assertFalse((wt / "gateway" / "target").exists())

    def test_archive_never_deletes_shared_cargo_target_root(self) -> None:
        wt = self.prepare_worktree("issue-912")
        target_root = self.root / "target-root-shared"
        target_root.mkdir(parents=True)
        (target_root / "keep.bin").write_text("shared", encoding="utf-8")
        (wt / "gateway").mkdir(parents=True)
        (wt / "gateway" / "target").symlink_to(target_root)

        result = self.archive(wt, target_root=target_root)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((target_root / "keep.bin").exists(), "共享 target 根目录被误删")
        self.assertFalse((wt / "gateway" / "target").exists())

    def test_docs_describe_archive_test_cleanup(self) -> None:
        # 流程文档已迁至本机 ~/.orca/process-rules/environments.md；仓库内保留迁移指针。
        pointer = DOCS_ENV.read_text(encoding="utf-8")
        self.assertIn("/.orca/process-rules/", pointer)
        local_docs = Path.home() / ".orca" / "process-rules" / "environments.md"
        if local_docs.is_file():
            docs = local_docs.read_text(encoding="utf-8")
            self.assertIn("test-stop.sh", docs)
            self.assertIn("归档", docs)
        else:
            self.assertIn("test-stop.sh", Path("aigateway-admin/scripts/test-stop.sh").name)


if __name__ == "__main__":
    unittest.main()
