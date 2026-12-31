"""#438 AC-3：测试环境初始化生成的 AGW_KEK 末字节规避 ASCII 空白（测试侧缓解）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ENV_SCRIPT = REPO_ROOT / "aigateway-admin" / "scripts" / "test-init-env.sh"

# 六类 ASCII 空白字节：空格、制表符、换行、回车、垂直制表、换页。
ASCII_WHITESPACE_CATEGORIES = {
    "20": "空格",
    "09": "制表",
    "0a": "换行",
    "0d": "回车",
    "0b": "垂直制表",
    "0c": "换页",
}
ASCII_WHITESPACE_BYTES = {int(pair, 16) for pair in ASCII_WHITESPACE_CATEGORIES}


def last_byte_category(last: int) -> str:
    for pair, name in ASCII_WHITESPACE_CATEGORIES.items():
        if int(pair, 16) == last:
            return name
    return "非空白"


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def last_byte_of_hex_key(key_hex: str) -> int:
    assert len(key_hex) == 64, f"AGW_KEK 应是 64 位十六进制，实际长度 {len(key_hex)}"
    return int(key_hex[-2:], 16)


def write_fake_openssl(path: Path) -> None:
    """假 openssl：按调用次数返回 FAKE_OPENSSL_32 里编排的十六进制值。"""
    script = f"""#!{sys.executable}
import json
import os
import sys

args = sys.argv[1:]
if len(args) < 3 or args[0] != "rand" or args[1] != "-hex":
    sys.stderr.write("fake openssl: unsupported args\\n")
    sys.exit(1)
kind = args[2]
state_dir = os.environ["FAKE_OPENSSL_STATE"]
counter = os.path.join(state_dir, f"count-{{kind}}")
n = int(open(counter, encoding="utf-8").read()) if os.path.exists(counter) else 0
n += 1
open(counter, "w", encoding="utf-8").write(str(n))
if kind == "32":
    candidates = json.loads(os.environ.get("FAKE_OPENSSL_32", "[]"))
    out = candidates[n - 1] if n <= len(candidates) else "c0" * 32
else:
    out = "d0" * 16 if n == 1 else f"{{0x70 + n:02x}}" * 16
print(out)
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


class TestEnvInitKekTailTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        write_fake_openssl(self.bin / "openssl")

    def run_init(self, local: Path, candidates: list[str] | None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["AGW_LOCAL_DIR"] = str(local)
        env["PATH"] = f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}"
        env["FAKE_OPENSSL_STATE"] = str(self.state)
        if candidates is not None:
            env["FAKE_OPENSSL_32"] = json.dumps(candidates)
        else:
            env.pop("FAKE_OPENSSL_32", None)
        return subprocess.run(
            ["bash", str(ENV_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO_ROOT,
        )

    def read_call_count(self, kind: str) -> int:
        counter = self.state / f"count-{kind}"
        return int(counter.read_text(encoding="utf-8")) if counter.exists() else 0

    # AC-3：六类空白末字节逐类重采样直到非空白，不打印任何生成值
    def test_ac3_init_env_resamples_whitespace_ending_kek_for_all_six_ascii_whitespace_bytes(self) -> None:
        for ws_hex, ws_name in ASCII_WHITESPACE_CATEGORIES.items():
            with self.subTest(last_byte=ws_name):
                # 每次子用例重置调用计数与状态
                for counter in self.state.glob("count-*"):
                    counter.unlink()
                local = self.root / f"local-{ws_hex}"
                clean_1 = "a1" * 31 + "7f"
                clean_2 = "b2" * 31 + "7f"
                clean_3 = "c3" * 31 + "7f"
                bad = "d4" * 31 + ws_hex
                clean_4 = "e5" * 31 + "7f"
                # 前三次是网关/管理/上游令牌；总钥匙连续两次末字节空白后才给出干净值
                candidates = [clean_1, clean_2, clean_3, bad, bad, clean_4]

                result = self.run_init(local, candidates)

                self.assertEqual(result.returncode, 0, result.stderr)
                env_file = local / "test.env"
                self.assertTrue(env_file.is_file(), result.stdout + result.stderr)
                values = parse_env(env_file)
                kek_hex = values.get("AGW_KEK", "")
                self.assertTrue(
                    bool(re.fullmatch(r"[0-9a-f]{64}", kek_hex)),
                    "AGW_KEK 应为 64 位小写十六进制（值不打印）",
                )
                last = last_byte_of_hex_key(kek_hex)
                self.assertTrue(
                    last not in ASCII_WHITESPACE_BYTES,
                    f"末字节类别{ws_name}的候选不应被选为 AGW_KEK（类别 {last_byte_category(last)}）",
                )
                self.assertFalse(
                    kek_hex == bad,
                    f"末字节类别{ws_name}的候选不应被选为 AGW_KEK（值不打印）",
                )
                self.assertGreaterEqual(
                    self.read_call_count("32"),
                    6,
                    "总钥匙连续两个空白末字节候选应触发重采样（前三个是其它令牌）",
                )
                combined = result.stdout + result.stderr
                for value in [*candidates, kek_hex]:
                    self.assertFalse(
                        value in combined,
                        "初始化输出不得打印口令或总钥匙明文（值不打印）",
                    )

    # AC-3：真实 openssl 多组生成检查末字节类别，不打印明文；失败样本如实计数
    def test_ac3_real_generation_groups_have_non_whitespace_last_byte_without_printing_secrets(self) -> None:
        groups = 40
        seen_keys: set[str] = set()
        failures: list[str] = []
        for index in range(groups):
            local = self.root / f"real-{index}"
            env = dict(os.environ)
            env["AGW_LOCAL_DIR"] = str(local)
            env.pop("FAKE_OPENSSL_32", None)
            result = subprocess.run(
                ["bash", str(ENV_SCRIPT)],
                capture_output=True,
                text=True,
                env=env,
                cwd=REPO_ROOT,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            values = parse_env(local / "test.env")
            kek_hex = values.get("AGW_KEK", "")
            self.assertTrue(
                bool(re.fullmatch(r"[0-9a-f]{64}", kek_hex)),
                "AGW_KEK 应为 64 位小写十六进制（值不打印）",
            )
            last = last_byte_of_hex_key(kek_hex)
            if last in ASCII_WHITESPACE_BYTES:
                failures.append(f"第 {index + 1} 组末字节类别{last_byte_category(last)}")
            seen_keys.add(kek_hex)
            combined = result.stdout + result.stderr
            for value in values.values():
                if len(value) >= 16:
                    self.assertFalse(
                        value in combined, "初始化输出不得打印口令明文（值不打印）"
                    )
        self.assertEqual(
            failures,
            [],
            f"{groups} 组生成中有 {len(failures)} 组总钥匙末字节为 ASCII 空白：{'; '.join(failures)}",
        )
        self.assertGreater(len(seen_keys), 1, "多次生成的总钥匙不应写死为同一个值")


if __name__ == "__main__":
    unittest.main()
