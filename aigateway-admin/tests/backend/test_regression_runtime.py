"""回归运行期辅助模块与 run-checks 的单元测试（议题 #302）。

通过 node 直接导入 `aigateway-admin/scripts/regression-runtime.mjs`，并用临时
副本运行 `run-checks.sh`，验证：

- 浏览器启动互斥锁：存活持有者阻塞、释放后放行、死 PID 与超龄锁接管、并发接管只有一个赢家；
- 浏览器启动超时重试：只重试启动超时，其它失败不重试且次数有上限；
- `AGW_ADMIN_BASE` / `AGW_GATEWAY_BASE` 校验：缺失、非法或指向保留端口时拒绝；
- 动态端口避开保留端口与本次回归自身地址；
- 共享夹具修复：按唯一清单补齐缺失种子行、幂等、不动无关行，与 `dev-init-db.sh` 一致；
- `run-checks.sh`：拒绝保留端口、失败/SIGKILL 后下一支前重建夹具、中断时回收整个进程组
  与浏览器锁、输出不再写死 `/tmp/regress-<名>.out`；
- 单独运行回归脚本且地址指向保留端口时直接拒绝、不碰数据与浏览器锁。
"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ADMIN_ROOT = REPO_ROOT / "aigateway-admin"
SCRIPTS = ADMIN_ROOT / "scripts"
RUNTIME = SCRIPTS / "regression-runtime.mjs"
RUN_CHECKS = SCRIPTS / "run-checks.sh"
SCHEMA = REPO_ROOT / "gateway" / "registry-schema.sql"
NODE = shutil.which("node") or ""
SQLITE = shutil.which("sqlite3") or ""

SAFE_BASES = {
    "AGW_ADMIN_BASE": "http://127.0.0.1:18788",
    "AGW_GATEWAY_BASE": "http://127.0.0.1:18180",
}
RESERVED_PORTS = [8788, 8790, 8792, 18081, 18091]
SEED_IDS = [
    "ds-form-1",
    "ds-form-e2e",
    "ds-cn-7",
    "ds-cn-4",
    "e2e-dead",
    "e2e-model-1",
    "ds-missing-1",
]
SEED_COLUMNS = (
    "id,provider_id,model_name,native_format,upstream_model,base_url,"
    "model_kind,priority,enabled,context_window,max_output_tokens"
)

PRELUDE = (
    "import { pathToFileURL } from 'node:url';\n"
    "const runtime = await import(pathToFileURL(process.argv[1]).href);\n"
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def node_env(extra: dict[str, str | None] | None = None) -> dict[str, str]:
    """去掉继承的 AGW_* 变量，填上安全地址，再应用 extra（值为 None 表示删除）。"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGW_")}
    env.update(SAFE_BASES)
    for key, value in (extra or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def run_node(
    code: str,
    env: dict[str, str] | None = None,
    timeout: float = 30,
    cwd: Path = ADMIN_ROOT,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [NODE, "--input-type=module", "-e", PRELUDE + code, str(RUNTIME)],
        cwd=str(cwd),
        env=env if env is not None else node_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def node_json(code: str, env: dict[str, str] | None = None, timeout: float = 30) -> dict:
    result = run_node(code, env=env, timeout=timeout)
    if result.returncode != 0:
        raise AssertionError(
            f"node 退出码 {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError(f"node 没有输出\nstderr:\n{result.stderr}")
    return json.loads(lines[-1])


def wait_until(predicate, timeout: float, interval: float = 0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def create_schema_db(db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    with SCHEMA.open("rb") as schema:
        subprocess.run([SQLITE, str(db)], stdin=schema, check=True, capture_output=True)


def query_rows(db: Path, sql: str) -> list[tuple]:
    with sqlite3.connect(str(db)) as conn:
        conn.row_factory = sqlite3.Row
        return [tuple(row) for row in conn.execute(sql)]


def seed_rows(db: Path) -> list[tuple]:
    placeholders = ",".join("?" for _ in SEED_IDS)
    with sqlite3.connect(str(db)) as conn:
        conn.row_factory = sqlite3.Row
        return [
            tuple(row)
            for row in conn.execute(
                f"SELECT {SEED_COLUMNS} FROM endpoints WHERE id IN ({placeholders}) ORDER BY id",
                SEED_IDS,
            )
        ]


def read_json_line(proc: subprocess.Popen[bytes], timeout: float = 15) -> dict:
    stdout = proc.stdout
    if stdout is None:
        raise AssertionError("node 输出管道未打开")
    ready, _, _ = select.select([stdout], [], [], timeout)
    if not ready:
        raise AssertionError("等待 node 输出超时")
    line = stdout.readline()
    if not line:
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        raise AssertionError(f"node 提前退出，stderr:\n{stderr}")
    return json.loads(line.decode("utf-8"))


@unittest.skipIf(not NODE, "需要 node")
class RegressionRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def lock_dir(self) -> Path:
        path = self.root / "locks"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def spawn_node(self, code: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = subprocess.Popen(
            [NODE, "--input-type=module", "-e", PRELUDE + code, str(RUNTIME)],
            cwd=str(ADMIN_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self._kill_proc, proc)
        return proc

    @staticmethod
    def _kill_proc(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # ── 浏览器锁 ──────────────────────────────────────────────────────────

    def test_browser_lock_blocks_second_holder_and_reports_owner(self) -> None:
        lock_dir = self.lock_dir()
        env = node_env({"TEST_LOCK_DIR": str(lock_dir)})
        holder_code = """
const lockDir = process.env.TEST_LOCK_DIR;
const lock = await runtime.acquireBrowserLock({ script: "holder-a", lockDir, waitMs: 3000 });
console.log(JSON.stringify({ event: "acquired", path: lock.path, pid: process.pid, startedAt: lock.startedAt }));
await new Promise((resolve) => setTimeout(resolve, 2500));
lock.release();
console.log(JSON.stringify({ event: "released", path: lock.path }));
"""
        holder = self.spawn_node(holder_code, env)
        acquired = read_json_line(holder)
        self.assertEqual(acquired["event"], "acquired")
        lock_path = Path(acquired["path"])
        self.assertTrue(lock_path.exists(), f"锁文件应存在：{lock_path}")
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["pid"], acquired["pid"])
        self.assertEqual(payload["script"], "holder-a")
        self.assertIn("startedAt", payload)

        waiter_code = """
const lockDir = process.env.TEST_LOCK_DIR;
try {
  const lock = await runtime.acquireBrowserLock({ script: "holder-b", lockDir, waitMs: 300 });
  console.log("ACQUIRED");
  lock.release();
} catch (error) {
  console.error(String(error?.message ?? error));
  process.exit(7);
}
"""
        blocked = run_node(waiter_code, env=env, timeout=15)
        combined = blocked.stdout + blocked.stderr
        self.assertNotIn("ACQUIRED", combined, "存活持有者持锁时另一支脚本不得同时拿到锁")
        self.assertNotEqual(blocked.returncode, 0, combined)
        self.assertIn("holder-a", combined, "等待超时应打印持有者脚本名")
        self.assertIn(str(acquired["pid"]), combined, "等待超时应打印持有者 PID")

        holder.wait(timeout=10)
        holder_err = holder.stderr.read().decode("utf-8", "replace") if holder.stderr else ""
        self.assertEqual(holder.returncode, 0, holder_err)
        self.assertFalse(lock_path.exists(), "持有者释放后锁文件应删除")

        after_code = """
const lockDir = process.env.TEST_LOCK_DIR;
const lock = await runtime.acquireBrowserLock({ script: "holder-c", lockDir, waitMs: 500 });
console.log("ACQUIRED");
lock.release();
"""
        after = run_node(after_code, env=env, timeout=15)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn("ACQUIRED", after.stdout)

    def test_browser_lock_defaults_match_protocol(self) -> None:
        data = node_json(
            "console.log(JSON.stringify({ wait: runtime.BROWSER_LOCK_WAIT_MS, stale: runtime.BROWSER_LOCK_STALE_MS }));"
        )
        self.assertEqual(data["wait"], 300_000, "等待上限应为 300 秒")
        self.assertGreater(data["stale"], 300_000, "残留判定上限必须大于单支脚本 5 分钟超时")
        self.assertLessEqual(data["stale"], 900_000, "残留判定上限不宜过长")

    def test_browser_lock_takes_over_dead_pid_and_old_lock(self) -> None:
        lock_dir = self.lock_dir()
        env = node_env({"TEST_LOCK_DIR": str(lock_dir)})
        lock_path = Path(
            node_json(
                "console.log(JSON.stringify({ path: runtime.browserLockPath(process.env.TEST_LOCK_DIR) }));",
                env=env,
            )["path"]
        )

        dead = subprocess.Popen(["true"])
        dead.wait(timeout=5)
        dead_pid = dead.pid
        self.assertFalse(pid_alive(dead_pid), "测试需要已退出进程的 PID")
        lock_path.write_text(
            json.dumps(
                {
                    "pid": dead_pid,
                    "script": "dead-holder",
                    "startedAt": "2026-01-01T00:00:00.000Z",
                }
            ),
            encoding="utf-8",
        )
        code = """
const lockDir = process.env.TEST_LOCK_DIR;
const lock = await runtime.acquireBrowserLock({ script: "taker-dead", lockDir, waitMs: 800 });
const content = JSON.parse((await import("node:fs")).readFileSync(lock.path, "utf8"));
console.log(JSON.stringify({ pid: process.pid, content, path: lock.path }));
lock.release();
"""
        dead_takeover = run_node(code, env=env, timeout=15)
        self.assertEqual(dead_takeover.returncode, 0, dead_takeover.stderr)
        taken = json.loads(dead_takeover.stdout.strip().splitlines()[-1])
        self.assertEqual(taken["content"]["script"], "taker-dead")
        self.assertEqual(taken["content"]["pid"], taken["pid"])
        self.assertFalse(Path(taken["path"]).exists(), "接管后释放应删除锁")

        old_started = time.strftime(
            "%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 11 * 60)
        )
        lock_path.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "script": "old-live-holder",
                    "startedAt": old_started,
                }
            ),
            encoding="utf-8",
        )
        old_code = """
const lockDir = process.env.TEST_LOCK_DIR;
const lock = await runtime.acquireBrowserLock({ script: "taker-old", lockDir, waitMs: 800 });
const content = JSON.parse((await import("node:fs")).readFileSync(lock.path, "utf8"));
console.log(JSON.stringify({ pid: process.pid, content, path: lock.path }));
lock.release();
"""
        old_takeover = run_node(old_code, env=env, timeout=15)
        self.assertEqual(old_takeover.returncode, 0, old_takeover.stderr)
        taken_old = json.loads(old_takeover.stdout.strip().splitlines()[-1])
        self.assertEqual(taken_old["content"]["script"], "taker-old")
        self.assertEqual(taken_old["content"]["pid"], taken_old["pid"])

    def test_browser_lock_stale_takeover_is_atomic_under_race(self) -> None:
        lock_dir = self.lock_dir()
        env = node_env({"TEST_LOCK_DIR": str(lock_dir)})
        lock_path = Path(
            node_json(
                "console.log(JSON.stringify({ path: runtime.browserLockPath(process.env.TEST_LOCK_DIR) }));",
                env=env,
            )["path"]
        )
        old_started = time.strftime(
            "%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 11 * 60)
        )
        lock_path.write_text(
            json.dumps(
                {"pid": os.getpid(), "script": "stale-holder", "startedAt": old_started}
            ),
            encoding="utf-8",
        )
        racer = """
const lockDir = process.env.TEST_LOCK_DIR;
try {
  const lock = await runtime.acquireBrowserLock({ script: "racer-" + process.pid, lockDir, waitMs: 400 });
  console.log("ACQUIRED");
  await new Promise((resolve) => setTimeout(resolve, 2000));
  lock.release();
} catch (error) {
  console.log("FAILED");
  process.exit(0);
}
"""
        procs = [self.spawn_node(racer, env) for _ in range(6)]
        results = []
        for proc in procs:
            out, _ = proc.communicate(timeout=15)
            results.append(out.decode("utf-8", "replace").strip())
        acquired = sum(1 for line in results if "ACQUIRED" in line)
        self.assertEqual(acquired, 1, f"并发接管残留锁只能有一个赢家：{results}")
        self.assertEqual(sum(1 for line in results if "FAILED" in line), 5, results)
        self.assertFalse(lock_path.exists(), "赢家释放后锁文件应删除")

    # ── 浏览器启动重试 ────────────────────────────────────────────────────

    def test_browser_launch_retries_only_startup_timeout(self) -> None:
        timeout_retry = node_json(
            """
let calls = 0;
const value = await runtime.launchBrowserWithRetry({
  maxAttempts: 3,
  launch: async () => {
    calls += 1;
    if (calls < 3) throw new Error("browserType.launch: Timeout 30000ms exceeded.");
    return { ok: true };
  },
});
console.log(JSON.stringify({ ok: value.ok, calls }));
"""
        )
        self.assertEqual(timeout_retry, {"ok": True, "calls": 3})

        non_timeout = node_json(
            """
let calls = 0;
try {
  await runtime.launchBrowserWithRetry({
    maxAttempts: 3,
    launch: async () => {
      calls += 1;
      throw new Error("Executable doesn't exist at /opt/google/chrome");
    },
  });
  console.log(JSON.stringify({ unexpected: true, calls }));
} catch (error) {
  console.log(JSON.stringify({ calls, message: String(error?.message ?? error) }));
}
"""
        )
        self.assertEqual(non_timeout["calls"], 1, "非启动超时失败不得重试")
        self.assertIn("Executable", non_timeout["message"])

        exhausted = node_json(
            """
let calls = 0;
try {
  await runtime.launchBrowserWithRetry({
    maxAttempts: 3,
    launch: async () => {
      calls += 1;
      throw new Error("Timeout 30000ms exceeded.");
    },
  });
  console.log(JSON.stringify({ unexpected: true, calls }));
} catch (error) {
  console.log(JSON.stringify({ calls, message: String(error?.message ?? error) }));
}
"""
        )
        self.assertEqual(exhausted["calls"], 3, "启动超时重试必须有上限")
        self.assertNotIn("unexpected", exhausted)

    # ── 地址校验与动态端口 ────────────────────────────────────────────────

    def validate(self, env: dict[str, str]) -> dict:
        return node_json(
            """
const env = JSON.parse(process.env.TEST_VALIDATE_ENV);
try {
  const result = runtime.validateBaseEnv(env);
  console.log(JSON.stringify({ ok: true, result }));
} catch (error) {
  console.log(JSON.stringify({ ok: false, message: String(error?.message ?? error) }));
}
""",
            env=node_env({"TEST_VALIDATE_ENV": json.dumps(env)}),
        )

    def test_validate_base_env_rejects_missing_invalid_and_reserved_ports(self) -> None:
        ok = self.validate(dict(SAFE_BASES))
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["result"]["adminBase"], SAFE_BASES["AGW_ADMIN_BASE"])
        self.assertEqual(ok["result"]["gatewayBase"], SAFE_BASES["AGW_GATEWAY_BASE"])

        for var in ("AGW_ADMIN_BASE", "AGW_GATEWAY_BASE"):
            missing = dict(SAFE_BASES)
            missing.pop(var)
            result = self.validate(missing)
            self.assertFalse(result["ok"], f"缺少 {var} 时必须拒绝")
            self.assertIn(var, result["message"])

            for value in ("127.0.0.1:18788", "http://127.0.0.1:abc", "ftp://127.0.0.1:18788"):
                invalid = dict(SAFE_BASES, **{var: value})
                result = self.validate(invalid)
                self.assertFalse(result["ok"], f"{var}={value} 时必须拒绝")
                self.assertIn(var, result["message"])

            for port in RESERVED_PORTS:
                reserved = dict(SAFE_BASES, **{var: f"http://127.0.0.1:{port}"})
                result = self.validate(reserved)
                self.assertFalse(result["ok"], f"{var} 指向保留端口 {port} 时必须拒绝")
                self.assertIn(str(port), result["message"])

    def test_allocate_port_avoids_reserved_and_configured_bases(self) -> None:
        data = node_json(
            """
const env = JSON.parse(process.env.TEST_VALIDATE_ENV);
const ports = [];
for (let i = 0; i < 20; i += 1) {
  ports.push(await runtime.allocatePort({ env }));
}
console.log(JSON.stringify({ reserved: [...runtime.RESERVED_PORTS], ports }));
""",
            env=node_env({"TEST_VALIDATE_ENV": json.dumps(SAFE_BASES)}),
        )
        reserved = set(data["reserved"])
        for port in RESERVED_PORTS:
            self.assertIn(port, reserved, f"RESERVED_PORTS 应包含 {port}")
        configured = {int(SAFE_BASES["AGW_ADMIN_BASE"].rsplit(":", 1)[1]), int(SAFE_BASES["AGW_GATEWAY_BASE"].rsplit(":", 1)[1])}
        for port in data["ports"]:
            self.assertIsInstance(port, int)
            self.assertGreater(port, 0)
            self.assertNotIn(port, reserved)
            self.assertNotIn(port, configured)

    # ── 共享夹具修复 ──────────────────────────────────────────────────────

    def test_fixture_repair_restores_missing_seeds_idempotently(self) -> None:
        db = self.root / "gw-reg.db"
        create_schema_db(db)
        env = node_env({"TEST_DB": str(db)})
        repair_code = """
const result = runtime.repairRegressionFixtures(process.env.TEST_DB);
console.log(JSON.stringify({ ok: true, result: result ?? null }));
"""
        first = run_node(repair_code, env=env)
        self.assertEqual(first.returncode, 0, first.stderr)

        rows = dict(
            (
                row[0],
                row,
            )
            for row in seed_rows(db)
        )
        self.assertEqual(sorted(rows), sorted(SEED_IDS), "修复后应补齐全部种子行")
        expected = {
            "ds-form-1": (45, 1, 128000, 8192),
            "ds-form-e2e": (44, 1, None, None),
            "ds-cn-7": (55, 1, None, None),
            "ds-cn-4": (70, 1, None, None),
            "e2e-dead": (1, 1, None, None),
            "e2e-model-1": (1, 1, None, None),
            "ds-missing-1": (1, 0, None, None),
        }
        for seed_id, (priority, enabled, context, max_out) in expected.items():
            row = rows[seed_id]
            self.assertEqual(row[1], "deepseek")
            self.assertEqual((row[7], row[8], row[9], row[10]), (priority, enabled, context, max_out))

        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO endpoints "
                "(id,provider_id,model_name,native_format,upstream_model,base_url,model_kind,priority,enabled) "
                "VALUES ('user-custom-1','deepseek','custom-model','anthropic_messages','custom-model',"
                "'https://api.deepseek.com','chat',5,1)"
            )
            conn.execute("DELETE FROM endpoints WHERE id IN ('ds-form-e2e','ds-missing-1')")
        second = run_node(repair_code, env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        restored = dict((row[0], row) for row in seed_rows(db))
        self.assertEqual(sorted(restored), sorted(SEED_IDS))
        self.assertEqual(restored["ds-form-e2e"], rows["ds-form-e2e"])
        self.assertEqual(restored["ds-missing-1"], rows["ds-missing-1"])
        self.assertEqual(
            query_rows(db, "SELECT id FROM endpoints WHERE id='user-custom-1'"),
            [("user-custom-1",)],
            "修复不得删除无关行",
        )
        snapshot_after = query_rows(
            db, f"SELECT {SEED_COLUMNS} FROM endpoints ORDER BY id"
        )
        third = run_node(repair_code, env=env)
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertEqual(
            query_rows(db, f"SELECT {SEED_COLUMNS} FROM endpoints ORDER BY id"),
            snapshot_after,
            "连续修复应幂等，不改动已成形的夹具",
        )

    def test_seed_manifest_is_shared_with_dev_init_db(self) -> None:
        repaired_db = self.root / "repaired.db"
        create_schema_db(repaired_db)
        result = run_node(
            "runtime.repairRegressionFixtures(process.env.TEST_DB);",
            env=node_env({"TEST_DB": str(repaired_db)}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        local = self.root / "local"
        local.mkdir()
        gateway_port = free_port()
        admin_port = free_port()
        (local / "env.sh").write_text(
            f'GATEWAY_LISTEN_ADDR="127.0.0.1:{gateway_port}"\nADMIN_PORT="{admin_port}"\n',
            encoding="utf-8",
        )
        init_env = node_env(
            {
                "AGW_LOCAL_DIR": str(local),
                "AGW_GATEWAY_ROOT": str(REPO_ROOT),
            }
        )
        init = subprocess.run(
            ["bash", str(SCRIPTS / "dev-init-db.sh")],
            cwd=str(ADMIN_ROOT),
            env=init_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        self.assertEqual(
            seed_rows(local / "db" / "gw-reg.db"),
            seed_rows(repaired_db),
            "dev-init-db.sh 与夹具修复必须使用同一份种子清单",
        )

    # ── 单独运行脚本的地址校验 ────────────────────────────────────────────

    def test_standalone_script_rejects_reserved_base_before_side_effects(self) -> None:
        local = self.root / "local"
        (local / "db").mkdir(parents=True)
        lock_dir = self.root / "locks"
        env = node_env(
            {
                "AGW_LOCAL_DIR": str(local),
                "AGW_ADMIN_BASE": "http://127.0.0.1:8792",
                "AGW_GATEWAY_BASE": "http://127.0.0.1:18000",
                "AGW_BROWSER_LOCK_DIR": str(lock_dir),
            }
        )
        result = subprocess.run(
            [NODE, str(SCRIPTS / "check-milestone-a.mjs")],
            cwd=str(ADMIN_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("8792", output, f"应明确拒绝保留端口：{output}")
        self.assertTrue(
            any(word in output for word in ("保留", "reserved", "不允许", "禁止")),
            f"拒绝信息应说明是保留端口：{output}",
        )
        lock_files = list(lock_dir.glob("*")) if lock_dir.exists() else []
        self.assertEqual(lock_files, [], f"校验失败前不得创建浏览器锁：{lock_files}")


@unittest.skipIf(not NODE or not SQLITE, "需要 node 与 sqlite3")
class RunChecksStabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.admin = self.root / "aigateway-admin"
        shutil.copytree(SCRIPTS, self.admin / "scripts")
        self.local = self.admin / ".local"
        (self.local / "db").mkdir(parents=True)
        self.db = self.local / "db" / "gw-reg.db"
        create_schema_db(self.db)
        (self.local / "env.sh").write_text(
            f'GATEWAY_LISTEN_ADDR="127.0.0.1:{free_port()}"\nADMIN_PORT="{free_port()}"\n',
            encoding="utf-8",
        )
        gateway = self.root / "gateway"
        gateway.mkdir()
        shutil.copy2(SCHEMA, gateway / "registry-schema.sql")
        self.locks = self.root / "locks"
        self.locks.mkdir()
        self.addCleanup(self._clean_legacy_outputs)

    @staticmethod
    def _clean_legacy_outputs() -> None:
        for name in ("check-hold", "check-kill", "check-see", "check-noop"):
            legacy = Path(f"/tmp/regress-{name}.out")
            if legacy.exists():
                legacy.unlink()

    def base_env(self, extra: dict[str, str | None] | None = None) -> dict[str, str]:
        env = node_env(
            {
                "AGW_LOCAL_DIR": str(self.local),
                "AGW_ADMIN_BASE": f"http://127.0.0.1:{free_port()}",
                "AGW_GATEWAY_BASE": f"http://127.0.0.1:{free_port()}",
                "AGW_BROWSER_LOCK_DIR": str(self.locks),
            }
        )
        for key, value in (extra or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def write_script(self, name: str, source: str) -> None:
        path = self.admin / "scripts" / f"{name}.mjs"
        path.write_text(source, encoding="utf-8")

    def run_checks(
        self,
        picks: list[str],
        env: dict[str, str],
        timeout: float = 40,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.admin / "scripts" / "run-checks.sh"), *picks],
            cwd=str(self.admin),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def test_run_checks_rejects_missing_invalid_and_reserved_bases(self) -> None:
        marker = self.root / "marker"
        self.write_script(
            "check-noop",
            "import fs from 'node:fs';\n"
            "fs.writeFileSync(process.env.FAKE_MARKER, 'ran');\n",
        )
        cases: list[tuple[str, dict[str, str | None], str]] = []
        cases.append(("missing admin", {"AGW_ADMIN_BASE": None}, "AGW_ADMIN_BASE"))
        cases.append(("missing gateway", {"AGW_GATEWAY_BASE": None}, "AGW_GATEWAY_BASE"))
        for port in RESERVED_PORTS:
            cases.append(
                ("reserved admin", {"AGW_ADMIN_BASE": f"http://127.0.0.1:{port}"}, str(port))
            )
            cases.append(
                ("reserved gateway", {"AGW_GATEWAY_BASE": f"http://127.0.0.1:{port}"}, str(port))
            )
        cases.append(
            ("invalid admin", {"AGW_ADMIN_BASE": "127.0.0.1:18788"}, "AGW_ADMIN_BASE")
        )

        for label, override, expected in cases:
            if marker.exists():
                marker.unlink()
            env = self.base_env(override)
            env["FAKE_MARKER"] = str(marker)
            result = self.run_checks(["check-noop"], env)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, f"{label}: {output}")
            self.assertFalse(marker.exists(), f"{label}: 地址校验失败时不得运行脚本")
            self.assertIn(expected, output, f"{label}: 拒绝信息应点出问题：{output}")

    def test_run_checks_repairs_fixture_before_next_script_after_sigkill(self) -> None:
        self.write_script(
            "check-kill",
            "import { execFileSync } from 'node:child_process';\n"
            "import path from 'node:path';\n"
            "const db = path.join(process.env.AGW_LOCAL_DIR, 'db', 'gw-reg.db');\n"
            "execFileSync('sqlite3', [db, \"DELETE FROM endpoints WHERE id='ds-form-e2e';\"]);\n"
            "process.kill(process.pid, 'SIGKILL');\n",
        )
        self.write_script(
            "check-see",
            "import { execFileSync } from 'node:child_process';\n"
            "import path from 'node:path';\n"
            "const db = path.join(process.env.AGW_LOCAL_DIR, 'db', 'gw-reg.db');\n"
            "const count = execFileSync('sqlite3', [db, "
            "\"SELECT count(*) FROM endpoints WHERE id='ds-form-e2e';\"]).toString().trim();\n"
            "process.exit(count === '1' ? 0 : 3);\n",
        )
        result = self.run_checks(["check-kill", "check-see"], self.base_env(), timeout=60)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertRegex(
            result.stdout,
            r"check-see\s+退出码\s+0\b",
            f"前一支被 SIGKILL 后，下一支开始前应自动重建夹具：{output}",
        )
        self.assertEqual(
            query_rows(self.db, "SELECT count(*) FROM endpoints WHERE id='ds-form-e2e'"),
            [(1,)],
        )

    def test_run_checks_kills_process_group_and_removes_browser_lock_on_interrupt(self) -> None:
        self.write_script(
            "check-hold",
            "import { acquireBrowserLock } from './regression-runtime.mjs';\n"
            "import { spawn } from 'node:child_process';\n"
            "import fs from 'node:fs';\n"
            "const lock = await acquireBrowserLock({ script: 'check-hold', "
            "lockDir: process.env.AGW_BROWSER_LOCK_DIR, waitMs: 2000 });\n"
            "const child = spawn('bash', ['-c', \"trap '' INT TERM; sleep 300\"], { stdio: 'ignore' });\n"
            "fs.writeFileSync(process.env.FAKE_PID_FILE, JSON.stringify({ "
            "scriptPid: process.pid, grandchildPid: child.pid, lockPath: lock.path }));\n"
            "await new Promise(() => {});\n",
        )
        pid_file = self.root / "pids.json"
        env = self.base_env({"FAKE_PID_FILE": str(pid_file)})
        old_output = Path("/tmp/regress-check-hold.out")
        if old_output.exists():
            old_output.unlink()
        proc = subprocess.Popen(
            ["bash", str(self.admin / "scripts" / "run-checks.sh"), "check-hold"],
            cwd=str(self.admin),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        pids = None
        try:
            self.assertTrue(
                wait_until(pid_file.exists, 20),
                "被跑脚本没有启动并写出 PID 文件",
            )
            pids = json.loads(pid_file.read_text(encoding="utf-8"))
            self.assertTrue(Path(pids["lockPath"]).exists(), "脚本运行期间应持有浏览器锁")
            os.killpg(proc.pid, signal.SIGINT)
            try:
                stdout, stderr = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                stdout, stderr = proc.communicate(timeout=5)
                self.fail("run-checks 收到 SIGINT 后没有在宽限期内退出")
            self.assertNotEqual(proc.returncode, 0, stdout.decode() + stderr.decode())
            self.assertTrue(
                wait_until(
                    lambda: not pid_alive(pids["scriptPid"])
                    and not pid_alive(pids["grandchildPid"]),
                    20,
                ),
                "中断后整个进程组（含忽略 SIGTERM 的孙进程）都必须被回收",
            )
            self.assertFalse(Path(pids["lockPath"]).exists(), "脚本被中断后浏览器锁应删除")
            self.assertFalse(
                old_output.exists(),
                "单支输出不得继续写死到 /tmp/regress-<名>.out",
            )
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            if pids:
                for key in ("scriptPid", "grandchildPid"):
                    pid = pids.get(key)
                    if pid and pid_alive(pid):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
            if old_output.exists():
                old_output.unlink()


if __name__ == "__main__":
    unittest.main()
