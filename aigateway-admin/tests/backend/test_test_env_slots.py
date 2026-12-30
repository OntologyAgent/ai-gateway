"""测试环境 2 套并行 slot：compose 变量化默认值与 slot2 渲染、test-stop.sh 项目前缀匹配规则。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
ADMIN_SCRIPTS = REPO_ROOT / "aigateway-admin" / "scripts"
COMPOSE_TEST = REPO_ROOT / "compose.test.yaml"

try:
    from tests.backend.test_worktree_archive import FAKE_DOCKER
except ImportError:
    from test_worktree_archive import FAKE_DOCKER

VAR_PATTERN = re.compile(r"\$\{([A-Z0-9_]+):-([^}]*)\}")
SLOT2_ENV = {
    "AGW_TEST_PROJECT": "aigateway-test-351",
    "AGW_TEST_IMAGE_TAG": "test-351",
    "AGW_TEST_GATEWAY_PORT": "18091",
    "AGW_TEST_ADMIN_PORT": "8792",
    "AGW_TEST_GATEWAY_CONTAINER": "aigw-test-351",
    "AGW_TEST_ADMIN_CONTAINER": "aigw-admin-test-351",
}


def render_tree(value: Any, env: dict[str, str]) -> Any:
    if isinstance(value, str):
        return VAR_PATTERN.sub(lambda m: env.get(m.group(1), m.group(2)), value)
    if isinstance(value, list):
        return [render_tree(item, env) for item in value]
    if isinstance(value, dict):
        return {key: render_tree(item, env) for key, item in value.items()}
    return value


def port_strings(ports: Any) -> list[str]:
    result: list[str] = []
    for item in ports:
        if isinstance(item, dict):
            result.append(f"{item.get('host_ip', '')}:{item['published']}:{item['target']}")
        else:
            result.append(str(item))
    return result


def render_compose(env: dict[str, str] | None = None) -> dict[str, Any]:
    raw = yaml.safe_load(COMPOSE_TEST.read_text(encoding="utf-8"))
    return render_tree(raw, env or {})


class ComposeSlotsTests(unittest.TestCase):
    def assert_slot1(self, doc: dict[str, Any], *, cli_rendered: bool = False) -> None:
        self.assertEqual(doc["name"], "aigateway-test")
        gateway = doc["services"]["gateway"]
        admin = doc["services"]["admin"]
        self.assertEqual(gateway["image"], "ai-gateway-passthrough:test")
        self.assertEqual(gateway["container_name"], "aigw-test")
        self.assertEqual(port_strings(gateway["ports"]), ["127.0.0.1:18081:8080"])
        self.assertEqual(
            gateway["environment"]["GATEWAY_CORS_ORIGINS"], "http://127.0.0.1:8790"
        )
        self.assertEqual(admin["image"], "aigateway-admin:test")
        self.assertEqual(admin["container_name"], "aigw-admin-test")
        self.assertEqual(port_strings(admin["ports"]), ["127.0.0.1:8790:8788"])
        self.assertEqual(
            admin["environment"]["GATEWAY_PUBLIC_URL"], "http://127.0.0.1:18081"
        )
        self.assertEqual(admin["environment"]["GATEWAY_BASE_URL"], "http://gateway:8080")
        for key in ("NO_PROXY", "no_proxy"):
            values = admin["environment"][key].split(",")
            self.assertIn("gateway", values)
            self.assertIn("localhost", values)
            self.assertIn("127.0.0.1", values)
            self.assertIn("host.docker.internal", values)
            self.assertNotIn("aigw-test", values)
        if not cli_rendered:
            for service in (gateway, admin):
                self.assertIn("./aigateway-admin/.local/test.env", service["env_file"])
                self.assertEqual(
                    service["volumes"], ["./aigateway-admin/.local/test/data:/data"]
                )

    def test_defaults_match_slot1(self) -> None:
        raw = COMPOSE_TEST.read_text(encoding="utf-8")
        for name, default in (
            ("AGW_TEST_PROJECT", "aigateway-test"),
            ("AGW_TEST_IMAGE_TAG", "test"),
            ("AGW_TEST_GATEWAY_PORT", "18081"),
            ("AGW_TEST_ADMIN_PORT", "8790"),
            ("AGW_TEST_GATEWAY_CONTAINER", "aigw-test"),
            ("AGW_TEST_ADMIN_CONTAINER", "aigw-admin-test"),
        ):
            self.assertIn("${%s:-%s}" % (name, default), raw)
        self.assert_slot1(render_compose())

    def test_slot2_overrides_project_containers_ports_images_and_urls(self) -> None:
        doc = render_compose(SLOT2_ENV)
        self.assertEqual(doc["name"], "aigateway-test-351")
        gateway = doc["services"]["gateway"]
        admin = doc["services"]["admin"]
        self.assertEqual(gateway["image"], "ai-gateway-passthrough:test-351")
        self.assertEqual(gateway["container_name"], "aigw-test-351")
        self.assertEqual(gateway["ports"], ["127.0.0.1:18091:8080"])
        self.assertEqual(
            gateway["environment"]["GATEWAY_CORS_ORIGINS"], "http://127.0.0.1:8792"
        )
        self.assertEqual(admin["image"], "aigateway-admin:test-351")
        self.assertEqual(admin["container_name"], "aigw-admin-test-351")
        self.assertEqual(admin["ports"], ["127.0.0.1:8792:8788"])
        self.assertEqual(
            admin["environment"]["GATEWAY_PUBLIC_URL"], "http://127.0.0.1:18091"
        )
        self.assertEqual(admin["environment"]["GATEWAY_BASE_URL"], "http://gateway:8080")
        # NO_PROXY 走 compose 服务名 gateway，不随容器名/项目名变化
        for key in ("NO_PROXY", "no_proxy"):
            values = admin["environment"][key].split(",")
            self.assertIn("gateway", values)
            self.assertNotIn("aigw-test-351", values)

    def test_partial_overrides_only_change_configured_fields(self) -> None:
        doc = render_compose({"AGW_TEST_PROJECT": "aigateway-test-352"})
        self.assertEqual(doc["name"], "aigateway-test-352")
        self.assertEqual(doc["services"]["gateway"]["container_name"], "aigw-test")
        self.assertEqual(doc["services"]["admin"]["ports"], ["127.0.0.1:8790:8788"])
        self.assertEqual(doc["services"]["gateway"]["image"], "ai-gateway-passthrough:test")

    def test_compose_cli_render_when_available(self) -> None:
        docker = shutil.which("docker")
        env_file = REPO_ROOT / "aigateway-admin" / ".local" / "test.env"
        if not docker or not env_file.is_file():
            self.skipTest("本机没有 docker 或 test.env，跳过 compose CLI 渲染核对")
        probe = subprocess.run(
            [docker, "compose", "version"], capture_output=True, text=True
        )
        if probe.returncode != 0:
            self.skipTest("docker compose 插件不可用")
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AGW_TEST_")}
        default = subprocess.run(
            [docker, "compose", "-f", str(COMPOSE_TEST), "config", "--format", "json"],
            capture_output=True,
            text=True,
            env=clean_env,
        )
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assert_slot1(json.loads(default.stdout), cli_rendered=True)
        slot2 = subprocess.run(
            [docker, "compose", "-f", str(COMPOSE_TEST), "config", "--format", "json"],
            capture_output=True,
            text=True,
            env={**clean_env, **SLOT2_ENV},
        )
        self.assertEqual(slot2.returncode, 0, slot2.stderr)
        rendered = json.loads(slot2.stdout)
        self.assertEqual(rendered["name"], SLOT2_ENV["AGW_TEST_PROJECT"])
        self.assertEqual(
            rendered["services"]["gateway"]["container_name"],
            SLOT2_ENV["AGW_TEST_GATEWAY_CONTAINER"],
        )


class TestStopMatchingTests(unittest.TestCase):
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
        self.worktree = self.prepare_worktree("worktree-a")
        self.other = self.prepare_worktree("worktree-other")

    def prepare_worktree(self, name: str) -> Path:
        wt = self.root / name
        scripts = wt / "aigateway-admin" / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(ADMIN_SCRIPTS / "test-stop.sh", scripts / "test-stop.sh")
        return wt

    def add_container(
        self, cid: str, *, project: str, working_dir: Path | str, status: str = "running"
    ) -> None:
        state = json.loads(self.docker_state.read_text(encoding="utf-8"))
        state["containers"].append(
            {
                "id": cid,
                "project": project,
                "working_dir": str(working_dir),
                "status": status,
                "ports": [],
            }
        )
        self.docker_state.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def containers(self) -> dict[str, dict[str, Any]]:
        return {
            c["id"]: c
            for c in json.loads(self.docker_state.read_text(encoding="utf-8"))["containers"]
        }

    def docker_calls(self) -> list[list[str]]:
        if not self.docker_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.docker_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def run_stop(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.worktree / "aigateway-admin" / "scripts" / "test-stop.sh")],
            capture_output=True,
            text=True,
            env=self.env,
        )

    def stopped_ids(self) -> set[str]:
        stopped: set[str] = set()
        for call in self.docker_calls():
            if call[:1] == ["stop"]:
                stopped.add(call[-1])
        return stopped

    def test_matches_slot1_and_slot2_of_own_worktree_only(self) -> None:
        self.add_container("slot1-gw", project="aigateway-test", working_dir=self.worktree)
        self.add_container("slot1-admin", project="aigateway-test", working_dir=self.worktree)
        self.add_container(
            "slot2-gw", project="aigateway-test-351", working_dir=self.worktree
        )
        self.add_container(
            "slot2-admin", project="aigateway-test-351", working_dir=self.worktree
        )
        self.add_container(
            "slot2-other", project="aigateway-test-351", working_dir=self.other
        )
        self.add_container("prod-same-dir", project="aigateway-prod", working_dir=self.worktree)
        self.add_container("prod-other-dir", project="aigateway-prod", working_dir=self.other)
        self.add_container("custom-project", project="aigw-dev-1", working_dir=self.worktree)
        self.add_container("similar-prefix", project="aigateway-testing", working_dir=self.worktree)

        result = self.run_stop()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            set(self.containers()),
            {
                "slot2-other",
                "prod-same-dir",
                "prod-other-dir",
                "custom-project",
                "similar-prefix",
            },
        )
        self.assertEqual(
            self.stopped_ids(),
            {"slot1-gw", "slot1-admin", "slot2-gw", "slot2-admin"},
        )
        self.assertIn("已停止并删除本工作树的 4 个测试容器", result.stdout)

    def test_production_containers_never_touched_even_same_worktree(self) -> None:
        self.add_container("prod-gw", project="aigateway-prod", working_dir=self.worktree)
        self.add_container("prod-admin", project="aigateway-prod", working_dir=self.worktree)

        result = self.run_stop()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(set(self.containers()), {"prod-gw", "prod-admin"})
        for c in self.containers().values():
            self.assertEqual(c["status"], "running")
        self.assertFalse(
            any(call[:1] in (["stop"], ["rm"]) for call in self.docker_calls()),
            self.docker_calls(),
        )
        self.assertIn("没有需要清理的测试容器", result.stdout)

    def test_no_containers_quiet_success(self) -> None:
        result = self.run_stop()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("没有需要清理的测试容器", result.stdout)


if __name__ == "__main__":
    unittest.main()
