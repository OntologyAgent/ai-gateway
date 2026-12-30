"""#370：minimatch 11.0.12 → 11.0.25（GHSA-p9q2-3w37-w9wr）的依赖锁定与门禁守卫。

覆盖 AC-1 至 AC-3 的自动化部分：
- 管理面锁文件中的 minimatch 固定为已修复版本 11.0.25，且不存在低于 11.0.25 的副本；
- @ts-morph/common 对 minimatch 的依赖范围仍被 11.0.25 满足；
- OSV 忽略清单未忽略该漏洞，CI 依赖扫描仍按原配置扫描三份锁文件（未绕过门禁）。
OSV 扫描 job 的实际结果与「未夹带其它改动」由人工验收步骤核对。
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

ROOT = Path(__file__).resolve().parents[3]
LOCK_PATH = ROOT / "aigateway-admin" / "package-lock.json"
OSV_CONFIG_PATH = ROOT / "osv-scanner.toml"
CI_PATH = ROOT / ".github" / "workflows" / "ci.yml"
FIXED_VERSION = "11.0.25"
AFFECTED_RANGE = "11.0.0 至 <11.0.25"
VULN_IDS = ("GHSA-p9q2-3w37-w9wr", "CVE-2026-162207")


def _version_tuple(version: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version.strip())
    if match is None:
        raise AssertionError(f"无法解析的版本号：{version!r}")
    return tuple(int(part) for part in match.groups())


def _caret_satisfied(version: str, range_expr: str) -> bool:
    """只支持本仓库出现的 ^x.y.z 形式（npm 语义）。"""
    match = re.fullmatch(r"\^(\d+)\.(\d+)\.(\d+)", range_expr.strip())
    if match is None:
        return False
    major, minor, patch = (int(part) for part in match.groups())
    lower = (major, minor, patch)
    if major > 0:
        upper = (major + 1, 0, 0)
    elif minor > 0:
        upper = (0, minor + 1, 0)
    else:
        upper = (0, 0, patch + 1)
    return lower <= _version_tuple(version) < upper


def _lock_packages() -> dict:
    return json.loads(LOCK_PATH.read_text(encoding="utf-8")).get("packages", {})


def _entries_for(packages: dict, name: str) -> dict[str, dict]:
    return {
        key: entry
        for key, entry in packages.items()
        if key.split("node_modules/")[-1] == name
    }


class MinimatchUpgradeLockTests(unittest.TestCase):
    def test_lockfile_pins_minimatch_to_fixed_version_11_0_25(self):
        packages = _lock_packages()
        entries = _entries_for(packages, "minimatch")
        self.assertTrue(entries, "package-lock.json 中应存在 minimatch 条目")
        self.assertIn("node_modules/minimatch", entries)
        installed = entries["node_modules/minimatch"].get("version")
        self.assertEqual(
            installed,
            FIXED_VERSION,
            f"minimatch 应升级到修复版本 {FIXED_VERSION}，实际 {installed}（受影响范围 {AFFECTED_RANGE}）",
        )

    def test_no_locked_minimatch_copy_stays_below_fixed_version(self):
        packages = _lock_packages()
        entries = _entries_for(packages, "minimatch")
        self.assertTrue(entries, "package-lock.json 中应存在 minimatch 条目")
        outdated = {
            key: entry.get("version")
            for key, entry in entries.items()
            if _version_tuple(str(entry.get("version"))) < _version_tuple(FIXED_VERSION)
        }
        self.assertEqual(
            outdated,
            {},
            f"仍锁定低于 {FIXED_VERSION} 的受影响 minimatch 版本：{outdated}",
        )

    def test_ts_morph_common_minimatch_range_is_satisfied(self):
        packages = _lock_packages()
        parents = _entries_for(packages, "@ts-morph/common")
        self.assertTrue(parents, "package-lock.json 中应存在 @ts-morph/common 条目")
        installed = packages["node_modules/minimatch"]["version"]
        for key, entry in parents.items():
            declared = (entry.get("dependencies") or {}).get("minimatch")
            self.assertIsInstance(declared, str, f"{key} 应声明 minimatch 依赖范围")
            self.assertTrue(
                _caret_satisfied(installed, declared),
                f"{key} 声明的 minimatch 范围 {declared!r} 应被 {installed} 满足",
            )


class OsvGateGuardTests(unittest.TestCase):
    def test_osv_config_does_not_ignore_the_vulnerability(self):
        text = OSV_CONFIG_PATH.read_text(encoding="utf-8")
        if tomllib is not None:
            data = tomllib.loads(text)
            ignored = data.get("IgnoredVulns") or data.get("ignored_vulns") or []
            if isinstance(ignored, dict):
                ignored = [ignored]
            ids = [str(item.get("id", "")) for item in ignored if isinstance(item, dict)]
        else:  # pragma: no cover
            ids = re.findall(r'^\s*id\s*=\s*"([^"]+)"', text, re.M)
        for vuln_id in VULN_IDS:
            self.assertFalse(
                any(vuln_id.lower() in item.lower() for item in ids),
                f"osv-scanner.toml 不应忽略 {vuln_id}（应升级依赖，而不是绕过门禁）；当前忽略项：{ids}",
            )
        self.assertNotIn(
            "GHSA-p9q2-3w37-w9wr",
            text,
            "osv-scanner.toml 不应出现该漏洞的忽略条目",
        )

    def test_ci_dependency_scan_still_scans_three_lockfiles_with_config(self):
        text = CI_PATH.read_text(encoding="utf-8")
        self.assertIn("osv-scanner", text, "CI 应保留 OSV-Scanner 依赖漏洞扫描")
        self.assertIn("--config /src/osv-scanner.toml", text, "扫描应继续使用仓库的 osv-scanner.toml")
        for lockfile in (
            "/src/gateway/Cargo.lock",
            "/src/aigateway-admin/package-lock.json",
            "/src/aigateway-admin/uv.lock",
        ):
            self.assertIn(lockfile, text, f"依赖扫描应继续扫描 {lockfile}")


if __name__ == "__main__":
    unittest.main()
