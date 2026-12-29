"""verify-app 与功能地图的单元测试。

通过 CLI 调用 aigateway-admin/scripts/verify-app.mjs，用本地假管理面服务验证：
- 功能地图解析与校验（编号唯一、字段齐全、页面路由都在 App.tsx 路由里）
- --list / --help / 按功能编号或测试方案 AC 选择
- 证据目录与 manifest/summary 结构、失败退出码、失败步骤与证据路径
- 口令、Cookie、令牌不落入证据文件、日志或摘要
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[3]
ADMIN_ROOT = REPO_ROOT / "aigateway-admin"
SCRIPT = ADMIN_ROOT / "scripts" / "verify-app.mjs"
NODE = shutil.which("node")

USERNAME = "verify-user"
PASSWORD = "very-secret-password-123"
COOKIE_VALUE = "session-cookie-secret-abcdef"
SECRET_FIELD = "TOPSECRET-VALUE-999"
NESTED_TOKEN = "NESTED-TOKEN-888"


class MockAdminHandler(http.server.BaseHTTPRequestHandler):
    """最小管理面：健康检查、登录会话、正常与失败接口。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, _format, *_args):  # noqa: A002 - 标准库签名
        return

    def _send_json(self, status: int, body: dict, headers: dict | None = None) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802 - 标准库签名
        path = urlparse(self.path).path
        cookie = self.headers.get("Cookie") or ""
        if path == "/api/health":
            self._send_json(200, {"ok": True, "admin_db_ready": True})
            return
        if path == "/api/gateway/version":
            self._send_json(200, {"version": "test-1.0", "build_commit": "abc1234"})
            return
        if path == "/api/test/ok":
            if f"agw_session={COOKIE_VALUE}" not in cookie:
                self._send_json(401, {"error": "unauthorized"})
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "label": "正常",
                    "items": [{"name": "a"}],
                    "secret": SECRET_FIELD,
                    "password": PASSWORD,
                    "token": NESTED_TOKEN,
                    "nested": {
                        "note": f"Cookie: agw_session={COOKIE_VALUE}",
                        "authorization": "Bearer should-be-redacted",
                    },
                },
            )
            return
        if path == "/api/test/fail":
            if f"agw_session={COOKIE_VALUE}" not in cookie:
                self._send_json(401, {"error": "unauthorized"})
                return
            self._send_json(500, {"error": "boom"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):  # noqa: N802 - 标准库签名
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        if path == "/api/auth/login":
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = {}
            if body.get("username") == USERNAME and body.get("password") == PASSWORD:
                self._send_json(
                    200,
                    {"ok": True},
                    headers={"Set-Cookie": f"agw_session={COOKIE_VALUE}; Path=/; HttpOnly"},
                )
            else:
                self._send_json(401, {"error": "invalid_credentials", "message": "登录名或密码不正确"})
            return
        if path == "/api/auth/logout":
            self._send_json(200, {"ok": True})
            return
        self._send_json(404, {"error": "not_found"})


def start_mock_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockAdminHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    return server, f"http://{host}:{port}"


def unused_base_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


def feature_entry(
    fm: str,
    name: str,
    spec: dict | str,
    *,
    route: str = "/providers",
    automation: str = "自动",
    steps: list[str] | None = None,
    expected: list[str] | None = None,
    omit: set[str] | None = None,
    override: dict[str, str] | None = None,
) -> str:
    omit = omit or set()
    override = override or {}
    if steps is None:
        steps = ["打开页面", "核对接口返回"]
    if expected is None:
        expected = ["页面可见", "接口返回符合预期"]
    spec_text = spec if isinstance(spec, str) else json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
    values = {
        "功能编号": fm,
        "功能名称": name,
        "所属分组": "测试分组",
        "页面入口路径": f"`{route}`",
        "适用角色/权限": "平台超管",
        "读写分类与数据影响/恢复/清理": "只读；无数据影响；无需清理。",
        "自动化程度": automation,
        "前置条件": "已登录",
        "操作步骤": "",
        "期望结果": "",
        "verify-app 检查": spec_text,
    }
    values.update(override)
    lines = [f"### {fm} {name}"]
    for label, value in values.items():
        if label in omit:
            continue
        if label == "操作步骤":
            lines.append("- 操作步骤：")
            lines.extend(f"  {index}. {item}" for index, item in enumerate(steps, 1))
        elif label == "期望结果":
            lines.append("- 期望结果：")
            lines.extend(f"  {index}. {item}" for index, item in enumerate(expected, 1))
        else:
            lines.append(f"- {label}：{value}")
    return "\n".join(lines)


def fixture_map(*entries: str, group: str = "测试分组") -> str:
    return "# 测试功能地图\n\n## " + group + "\n\n" + "\n\n".join(entries) + "\n"


OK_SPEC = {
    "type": "api",
    "request": {
        "path": "/api/test/ok",
        "expectStatus": 200,
        "expectJson": {"ok": True, "label": "正常"},
        "expectJsonKeys": ["items", "nested"],
    },
}


@unittest.skipUnless(NODE, "需要 node 才能运行 verify-app 单元测试")
class VerifyAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server, cls.base_url = start_mock_server()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)

    def write_map(self, text: str, name: str = "feature-map.md") -> Path:
        path = self.tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    def run_cli(
        self,
        args: list[str],
        *,
        map_path: Path | None = None,
        base_url: str | None = None,
        out_dir: Path | None = None,
        extra_env: dict[str, str] | None = None,
        password: str = PASSWORD,
    ) -> subprocess.CompletedProcess:
        command = [NODE, str(SCRIPT), *args]
        if map_path is not None:
            command.extend(["--map", str(map_path)])
        env = os.environ.copy()
        env.pop("AGW_ADMIN_USER", None)
        env.pop("AGW_ADMIN_PASSWORD", None)
        env.pop("AGW_VERIFY_OUT", None)
        env.pop("AGW_VERIFY_DEV_ACCOUNT", None)
        env["AGW_ADMIN_BASE"] = base_url or self.base_url
        env["AGW_ADMIN_USER"] = USERNAME
        env["AGW_ADMIN_PASSWORD"] = password
        env["AGW_VERIFY_OUT"] = str(out_dir or (self.tmp_path / "out"))
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env.update(extra_env or {})
        return subprocess.run(
            command,
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def run_dir(self, out_dir: Path, run_id: str) -> Path:
        return out_dir / run_id

    def read_manifest(self, run_dir: Path) -> dict:
        return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))

    def test_actual_feature_map_validates_and_lists(self) -> None:
        result = self.run_cli(["--validate"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("功能地图校验通过", result.stdout)
        listed = self.run_cli(["--list"])
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("FM-01", listed.stdout)
        self.assertIn("登录管理面", listed.stdout)
        self.assertIn("FM-54", listed.stdout)
        self.assertIn("FM-55", listed.stdout)
        self.assertIn("FM-61", listed.stdout)

    def test_actual_feature_map_product_fields_are_user_readable(self) -> None:
        map_text = (REPO_ROOT / "docs" / "feature-map.md").read_text(encoding="utf-8")
        self.assertIn("FM-55 编辑接入方展示属性", map_text)
        self.assertIn("FM-56 接入方详情添加线路", map_text)
        self.assertIn("FM-57 接入方详情同步上游模型", map_text)
        self.assertIn("FM-58 新建订阅", map_text)
        self.assertIn("FM-59 在新建接入方向导中使用新建订阅并应用变更", map_text)
        self.assertIn("FM-60 保存统计时区", map_text)
        self.assertIn("FM-61 立即备份", map_text)
        self.assertNotIn("打开发视觉手册", map_text)
        current = None
        forbidden = ["/api/", "GATEWAY_", "HTTP", "Cookie", "Authorization", "JSON"]
        for line in map_text.splitlines():
            if line.startswith("- 前置条件：") or line.startswith("- 操作步骤：") or line.startswith("- 期望结果："):
                current = line.split("：", 1)[0]
            elif not (current and (line.startswith("  ") or line.strip() == "")):
                if line.startswith("- "):
                    current = None
            if current and any(token in line for token in forbidden):
                self.fail(f"产品验收字段出现内部技术表述：{line}")

    def test_help_documents_usage_and_env(self) -> None:
        result = self.run_cli(["--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        for token in ["--feature", "--plan", "--ac", "--list", "AGW_ADMIN_BASE", "AGW_GATEWAY_BASE", "AGW_VERIFY_OUT", "AGW_ADMIN_USER", "AGW_ADMIN_PASSWORD"]:
            self.assertIn(token, result.stdout)

    def test_validation_rejects_bad_maps(self) -> None:
        cases = []
        entries = [feature_entry("FM-01", "正常条目", OK_SPEC), feature_entry("FM-02", "另一个", OK_SPEC)]
        cases.append(("编号重复", fixture_map(entries[0], feature_entry("FM-01", "重复条目", OK_SPEC)), "功能编号重复"))
        cases.append(("缺少字段", fixture_map(feature_entry("FM-01", "缺字段", OK_SPEC, omit={"前置条件"})), "缺少字段「前置条件」"))
        cases.append(
            (
                "路由不存在",
                fixture_map(feature_entry("FM-01", "坏路由", {"type": "page", "path": "/not-a-real-page"}, route="/not-a-real-page")),
                "不在 App.tsx 路由里",
            )
        )
        cases.append(("非法规格", fixture_map(feature_entry("FM-01", "坏规格", "{not json")), "不是合法 JSON"))
        cases.append(
            (
                "未知流程",
                fixture_map(feature_entry("FM-01", "坏流程", {"type": "flow", "flow": "no-such-flow"})),
                "未知 flow",
            )
        )
        cases.append(
            (
                "步骤缺失",
                fixture_map(feature_entry("FM-01", "没有步骤", OK_SPEC, steps=[])),
                "操作步骤",
            )
        )
        for label, text, expected in cases:
            with self.subTest(label=label):
                path = self.write_map(text, f"{label}.md")
                result = self.run_cli(["--validate"], map_path=path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)

    def test_feature_selection_errors(self) -> None:
        map_path = self.write_map(fixture_map(feature_entry("FM-01", "正常条目", OK_SPEC)))
        unknown = self.run_cli(["--feature", "FM-999"], map_path=map_path)
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("不存在编号", unknown.stderr)
        missing_value = self.run_cli(["--feature"], map_path=map_path)
        self.assertNotEqual(missing_value.returncode, 0)
        self.assertIn("缺少值", missing_value.stderr)

    def test_api_feature_report_evidence_and_redaction(self) -> None:
        map_path = self.write_map(fixture_map(feature_entry("FM-90", "接口检查", OK_SPEC)))
        out_dir = self.tmp_path / "out"
        result = self.run_cli(["--feature", "FM-90", "--run-id", "run-1"], map_path=map_path, out_dir=out_dir)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        run_dir = self.run_dir(out_dir, "run-1")
        for relative in ["manifest.json", "summary.md", "FM-90/log.txt", "FM-90/api-1.json"]:
            self.assertTrue((run_dir / relative).is_file(), relative)

        manifest = self.read_manifest(run_dir)
        self.assertEqual(manifest["tool"], "verify-app")
        self.assertEqual(manifest["runId"], "run-1")
        self.assertEqual(manifest["environment"]["adminBase"], self.base_url)
        self.assertEqual(manifest["summary"]["exitCode"], 0)
        self.assertEqual(manifest["summary"]["passed"], 1)
        self.assertEqual(manifest["summary"]["failed"], 0)
        self.assertTrue(manifest["health"]["admin"]["ok"])
        self.assertEqual(len(manifest["features"]), 1)
        record = manifest["features"][0]
        self.assertEqual(record["fm"], "FM-90")
        self.assertEqual(record["name"], "接口检查")
        self.assertEqual(record["verdict"], "通过")
        self.assertIsNone(record["failedStep"])
        self.assertEqual(record["ac"], [])
        self.assertIn("timezone", record)
        self.assertIn("runAt", record)
        self.assertIn("buildCommit", record)
        self.assertIn("verify-app", record["executor"]["name"])
        self.assertFalse(record["manualPending"])
        for key in ["preconditions", "dataImpact", "expected", "steps", "actual", "evidence"]:
            self.assertIn(key, record)
        self.assertEqual(record["steps"][0]["verdict"], "通过")
        self.assertIn("FM-90/api-1.json", record["evidence"]["files"])
        self.assertIn("FM-90/log.txt", record["evidence"]["files"])

        summary = (run_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("| FM-90 | 接口检查 |", summary)
        self.assertIn("通过", summary)
        self.assertIn("FM-90/api-1.json", summary)

        api_body = json.loads((run_dir / "FM-90/api-1.json").read_text(encoding="utf-8"))
        self.assertEqual(api_body["status"], 200)
        self.assertEqual(api_body["body"]["label"], "正常")

        # 敏感值不得出现在任何证据文件、日志或摘要里
        forbidden = [
            PASSWORD,
            COOKIE_VALUE,
            f"agw_session={COOKIE_VALUE}",
            SECRET_FIELD,
            NESTED_TOKEN,
            "should-be-redacted",
            "Authorization",
        ]
        all_text = ""
        for path in run_dir.rglob("*"):
            if path.is_file():
                all_text += path.read_text(encoding="utf-8", errors="replace")
        for needle in forbidden:
            with self.subTest(needle=needle):
                self.assertNotIn(needle, all_text)
        self.assertIn("[已脱敏]", (run_dir / "FM-90/api-1.json").read_text(encoding="utf-8"))

    def test_failure_exit_code_failed_step_and_evidence_path(self) -> None:
        spec = {
            "type": "api",
            "requests": [
                {"step": 1, "path": "/api/test/ok", "expectStatus": 200, "expectJsonKeys": ["ok"]},
                {"step": 2, "path": "/api/test/fail", "expectStatus": 200, "description": "第二步骤失败检查"},
            ],
        }
        map_path = self.write_map(
            fixture_map(
                feature_entry(
                    "FM-91",
                    "失败检查",
                    spec,
                    steps=["第一步正常", "第二步预期失败"],
                    expected=["第一步通过", "第二步应返回 200"],
                )
            )
        )
        out_dir = self.tmp_path / "out"
        result = self.run_cli(["--feature", "FM-91", "--run-id", "fail-1"], map_path=map_path, out_dir=out_dir)
        self.assertNotEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("失败：FM-91", combined)
        self.assertIn("步骤 2", combined)
        self.assertIn("FM-91/", combined)

        run_dir = self.run_dir(out_dir, "fail-1")
        manifest = self.read_manifest(run_dir)
        self.assertEqual(manifest["summary"]["failed"], 1)
        self.assertEqual(manifest["summary"]["exitCode"], 1)
        record = manifest["features"][0]
        self.assertEqual(record["verdict"], "失败")
        self.assertEqual(record["failedStep"]["step"], 2)
        self.assertIn("FM-91/", record["failedStep"]["evidence"])
        self.assertTrue((run_dir / record["failedStep"]["evidence"]).is_file())
        self.assertEqual([step["verdict"] for step in record["steps"]], ["通过", "失败"])
        summary = (run_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("失败步骤：步骤 2", summary)
        self.assertIn("FM-91/", summary)

    def test_plan_ac_selection_runs_referenced_features(self) -> None:
        map_path = self.write_map(
            fixture_map(
                feature_entry("FM-90", "接口检查", OK_SPEC),
                feature_entry("FM-92", "第二个接口", {"type": "api", "request": {"path": "/api/test/ok", "expectStatus": 200}}),
            )
        )
        plan = self.tmp_path / "plan.md"
        plan.write_text(
            "\n".join(
                [
                    "| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |",
                    "| --- | --- | --- | --- | --- |",
                    "| AC-1 | 无（人工） | 人工验收 | 不适用 | 引用 FM-90 执行 |",
                    "| AC-2 | 无（人工） | 人工验收 | 不适用 | FM-92：第二个功能 |",
                    "| AC-3 | 无（人工） | 人工验收 | 不适用 | 没有编号 |",
                ]
            ),
            encoding="utf-8",
        )
        out_dir = self.tmp_path / "out"
        result = self.run_cli(["--plan", str(plan), "--ac", "AC-1", "--run-id", "plan-1"], map_path=map_path, out_dir=out_dir)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        manifest = self.read_manifest(self.run_dir(out_dir, "plan-1"))
        self.assertEqual([item["fm"] for item in manifest["features"]], ["FM-90"])
        self.assertEqual(manifest["features"][0]["ac"], ["AC-1"])
        self.assertEqual(manifest["args"]["ac"]["FM-90"], ["AC-1"])

        no_fm = self.run_cli(["--plan", str(plan), "--ac", "AC-3"], map_path=map_path, out_dir=out_dir)
        self.assertNotEqual(no_fm.returncode, 0)
        self.assertIn("没有引用功能地图编号", no_fm.stderr)
        missing = self.run_cli(["--plan", str(plan), "--ac", "AC-9"], map_path=map_path, out_dir=out_dir)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("找不到验收条件 AC-9", missing.stderr)

    def test_health_failure_writes_evidence_and_skips_steps(self) -> None:
        map_path = self.write_map(fixture_map(feature_entry("FM-90", "接口检查", OK_SPEC)))
        out_dir = self.tmp_path / "out"
        result = self.run_cli(["--feature", "FM-90", "--run-id", "health-1"], map_path=map_path, base_url=unused_base_url(), out_dir=out_dir)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("健康探活失败", result.stderr)
        run_dir = self.run_dir(out_dir, "health-1")
        manifest = self.read_manifest(run_dir)
        self.assertFalse(manifest["health"]["admin"]["ok"])
        self.assertIn("健康探活失败", manifest["error"])
        self.assertIn("未知（健康探活失败", manifest["buildCommit"])
        self.assertEqual(manifest["features"], [])
        self.assertEqual(manifest["summary"]["exitCode"], 1)
        self.assertTrue((run_dir / "summary.md").is_file())
        self.assertIn("健康探活失败", (run_dir / "summary.md").read_text(encoding="utf-8"))
        self.assertFalse((run_dir / "FM-90/api-1.json").exists())

    def test_requires_write_skipped_by_default_and_gated_by_target(self) -> None:
        spec = {
            "type": "api",
            "requiresWrite": True,
            "request": {"path": "/api/test/ok", "expectStatus": 200},
        }
        map_path = self.write_map(fixture_map(feature_entry("FM-93", "写操作检查", spec, automation="部分自动（需人工）")))
        out_dir = self.tmp_path / "out"
        skipped = self.run_cli(["--feature", "FM-93", "--run-id", "skip-1"], map_path=map_path, out_dir=out_dir)
        self.assertEqual(skipped.returncode, 0, skipped.stderr + skipped.stdout)
        manifest = self.read_manifest(self.run_dir(out_dir, "skip-1"))
        record = manifest["features"][0]
        self.assertEqual(record["verdict"], "跳过")
        self.assertIn("requiresWrite", record["skipReason"])
        self.assertTrue(record["manualPending"])
        self.assertEqual(record["steps"], [])
        self.assertFalse((self.run_dir(out_dir, "skip-1") / "FM-93/api-1.json").exists())

        bad_flag = self.run_cli(["--feature", "FM-93", "--allow-write"], map_path=map_path, out_dir=out_dir)
        self.assertNotEqual(bad_flag.returncode, 0)
        self.assertIn("--target", bad_flag.stderr)

        allowed = self.run_cli(
            ["--feature", "FM-93", "--allow-write", "--target", "test", "--run-id", "write-1"],
            map_path=map_path,
            out_dir=out_dir,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr + allowed.stdout)
        manifest = self.read_manifest(self.run_dir(out_dir, "write-1"))
        self.assertEqual(manifest["features"][0]["verdict"], "通过")
        self.assertIn("写操作开关已开启", (self.run_dir(out_dir, "write-1") / "FM-93/log.txt").read_text(encoding="utf-8"))

    def test_partial_automation_marks_manual_pending(self) -> None:
        spec = {"type": "api", "request": {"path": "/api/test/ok", "expectStatus": 200}}
        map_path = self.write_map(fixture_map(feature_entry("FM-94", "部分自动", spec, automation="部分自动（写操作人工）")))
        out_dir = self.tmp_path / "out"
        result = self.run_cli(["--feature", "FM-94", "--run-id", "partial-1"], map_path=map_path, out_dir=out_dir)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        run_dir = self.run_dir(out_dir, "partial-1")
        manifest = self.read_manifest(run_dir)
        self.assertTrue(manifest["features"][0]["manualPending"])
        self.assertIn("通过（仅自动部分）", (run_dir / "summary.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
