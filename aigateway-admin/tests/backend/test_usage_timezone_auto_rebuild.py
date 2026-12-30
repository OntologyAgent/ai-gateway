"""议题 #124：统计时区保存后自动重载并重建用量日汇总（管理面后端单测与接口级测试）。

全部使用临时 SQLite 库与临时假网关二进制，不访问网络、不碰真实库与生产环境。
假网关二进制记录调用参数并按控制文件返回重建报告；`_run_admin` 与 `_gateway_reload`
用补丁模拟，审计文档经真实 `_record_reload` / 重建审计路径记录到内存列表。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.system import change_flow
from server.usage import summary as usage_summary

RETRY_MESSAGE = "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建"
REBUILD_UNAVAILABLE = "重建后明细 3 条与日汇总 2 条对不上，事务已回滚"


class TimezoneOpsDetectionTests(unittest.TestCase):
    def test_is_usage_timezone_ops_recognizes_only_day_offset_setting(self) -> None:
        try:
            from server.system import usage_rebuild
        except Exception as exc:  # pragma: no cover - 仅在实现缺失时走
            self.fail(f"缺少 server.system.usage_rebuild 模块：{type(exc).__name__}: {exc}")
        self.assertTrue(
            usage_rebuild.is_usage_timezone_ops(
                [
                    {"op": "provider.upsert", "id": "p1"},
                    {"op": "setting.upsert", "key": "usage.day_offset", "value": "+08:00"},
                ]
            )
        )
        self.assertTrue(
            usage_rebuild.is_usage_timezone_ops(
                [{"op": "setting.upsert", "key": "usage.day_offset", "value": "UTC"}]
            )
        )
        self.assertFalse(
            usage_rebuild.is_usage_timezone_ops(
                [{"op": "setting.upsert", "key": "usage.other", "value": "+08:00"}]
            )
        )
        self.assertFalse(usage_rebuild.is_usage_timezone_ops([{"op": "provider.upsert", "id": "p1"}]))
        self.assertFalse(usage_rebuild.is_usage_timezone_ops([]))
        self.assertFalse(usage_rebuild.is_usage_timezone_ops(None))
        self.assertFalse(usage_rebuild.is_usage_timezone_ops([{"op": "setting.upsert"}]))
        self.assertFalse(usage_rebuild.is_usage_timezone_ops(["not-a-dict"]))


class UsageTimezoneRebuildApiBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.registry = self.root / "reg.db"
        self.usage = self.root / "usage.db"
        self.keys = self.root / "keys.db"
        self.admin = self.root / "admin.db"
        self.gateway_log = self.root / "gateway-calls.jsonl"
        self.gateway_control = self.root / "gateway-control.json"
        self._init_registry()
        self._init_usage()
        self._init_keys()
        self.bin = self._write_fake_gateway()

        self.role = "platform_admin"
        self.reload_result = {"called": True, "ok": True, "detail": None, "endpoint_count": 2}
        self.admin_calls: list[dict] = []
        self.timeline: list[str] = []
        self.reload_calls = 0
        self.fail_rebuild_audit = False

        async def fake_run_admin(doc, plan_only):
            self.admin_calls.append({"doc": doc, "plan_only": plan_only})
            kind = doc.get("kind")
            ops = doc.get("ops") or []
            if kind == "config" and not ops:
                if self.fail_rebuild_audit:
                    raise RuntimeError("audit store unavailable")
                return 0, {"ok": True}, "", None
            if kind == "reload":
                return 0, {"ok": True}, "", None
            reload_required = any(
                isinstance(op, dict)
                and op.get("op") == "setting.upsert"
                and op.get("key") == "usage.day_offset"
                for op in ops
            )
            if plan_only:
                changes = []
                for op in ops:
                    if isinstance(op, dict):
                        changes.append(
                            {
                                "op": op.get("op"),
                                "id": op.get("key") or op.get("id") or op.get("op") or "x",
                            }
                        )
                return (
                    0,
                    {"ok": True, "changes": changes, "errors": [], "reload_required": reload_required},
                    None,
                    None,
                )
            for op in ops:
                if (
                    isinstance(op, dict)
                    and op.get("op") == "setting.upsert"
                    and op.get("key") == "usage.day_offset"
                ):
                    self._set_registry_offset(str(op.get("value")))
            return (
                0,
                {"ok": True, "changes": list(ops), "errors": [], "reload_required": reload_required},
                None,
                None,
            )

        async def fake_gateway_reload():
            self.reload_calls += 1
            self.timeline.append("reload")
            with open(self.gateway_log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": "reload"}, ensure_ascii=False) + "\n")
            return dict(self.reload_result)

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BIN", str(self.bin)),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "_session", side_effect=lambda request: self._ctx()),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(change_flow, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(change_flow, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )
        # 默认重建成功，偏移 +480 与初始登记库一致
        self.set_rebuild(offset_minutes=480)

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _ctx(self) -> dict:
        return {
            "account_id": "acc-root",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
            "must_change_password": False,
        }

    def _init_registry(self) -> None:
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT,
                source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL,
                ops_json TEXT NOT NULL DEFAULT '[]', category TEXT NOT NULL DEFAULT 'config',
                scope TEXT, detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
            );
            """
        )
        conn.execute("INSERT INTO settings (key, value) VALUES ('usage.day_offset', '+08:00')")
        conn.commit()
        conn.close()

    def _init_keys(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);
            """
        )
        conn.commit()
        conn.close()

    def _init_usage(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE usage_daily (
                day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL,
                project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
                model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL,
                status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
                rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
                cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
                PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
            );
            """
        )
        conn.execute("INSERT INTO usage_meta (key, value) VALUES ('day_offset_minutes', '480')")
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "2026-12-30", "org-a", "internal", "p1", "app1", "k1", "m-alpha",
                "deepseek", "e1", 200, 3, 0, 0, 30, 15, 2, 0, "2026-12-30T09:00:00Z",
            ),
        )
        conn.commit()
        conn.close()

    def _write_fake_gateway(self) -> Path:
        script = self.root / "fake-gateway.py"
        content = f"""#!/usr/bin/env python3
import json, os, sqlite3, sys, time

LOG = {json.dumps(str(self.gateway_log))}
CONTROL = {json.dumps(str(self.gateway_control))}
USAGE = {json.dumps(str(self.usage))}

def main():
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"argv": sys.argv[1:]}}, ensure_ascii=False) + "\\n")
    cfg = {{}}
    if os.path.exists(CONTROL):
        with open(CONTROL, encoding="utf-8") as fh:
            cfg = json.load(fh)
    sleep = float(cfg.get("sleep") or 0)
    if sleep:
        time.sleep(sleep)
    report = cfg.get("report") or {{
        "mode": "apply", "ok": True, "exit_code": 0, "usage": USAGE,
        "day_offset_minutes": 480, "timezone_label": "UTC+08:00", "events": 0,
        "backup": USAGE + ".bak", "backup_bytes": 1,
    }}
    if report.get("ok") and cfg.get("meta"):
        conn = sqlite3.connect(USAGE)
        try:
            for key, value in cfg["meta"].items():
                conn.execute(
                    "INSERT OR REPLACE INTO usage_meta (key, value) VALUES (?, ?)",
                    (key, str(value)),
                )
            conn.commit()
        finally:
            conn.close()
    text = cfg.get("raw_stdout")
    if text is None:
        text = json.dumps(report, ensure_ascii=False)
    print(text)
    sys.exit(int(cfg.get("exit_code", 0)))

if __name__ == "__main__":
    main()
"""
        script.write_text(content, encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return script

    def set_rebuild(
        self,
        *,
        offset_minutes: int = 480,
        timezone_label: str | None = None,
        events: int = 0,
        ok: bool = True,
        error: str | None = None,
        exit_code: int = 0,
        sleep: float = 0,
        update_meta: bool = True,
        raw_stdout: str | None = None,
    ) -> None:
        label = timezone_label or (
            "UTC" if offset_minutes == 0 else "UTC%s%02d:%02d" % (
                "-" if offset_minutes < 0 else "+",
                abs(offset_minutes) // 60,
                abs(offset_minutes) % 60,
            )
        )
        report = {
            "mode": "apply",
            "ok": ok,
            "exit_code": exit_code,
            "usage": str(self.usage),
            "day_offset_minutes": offset_minutes,
            "timezone_label": label,
            "events": events,
            "backup": str(self.usage) + ".bak",
            "backup_bytes": 10,
        }
        if error is not None:
            report = {"mode": "apply", "ok": False, "exit_code": exit_code or 1, "error": error}
        control: dict = {"report": report, "exit_code": 0 if ok else (exit_code or 1), "sleep": sleep}
        if ok and update_meta:
            control["meta"] = {
                "day_offset_minutes": str(offset_minutes),
                "rebuilt_at": "2026-12-30T12:00:00Z",
            }
        if raw_stdout is not None:
            control["raw_stdout"] = raw_stdout
        self.gateway_control.write_text(json.dumps(control, ensure_ascii=False), encoding="utf-8")

    def _set_registry_offset(self, value: str) -> None:
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('usage.day_offset', ?)",
                (value,),
            )
            conn.commit()
        finally:
            conn.close()

    def registry_offset(self) -> str | None:
        conn = sqlite3.connect(self.registry)
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = 'usage.day_offset'").fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def usage_meta_offset(self) -> str | None:
        conn = sqlite3.connect(self.usage)
        try:
            row = conn.execute(
                "SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'"
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def gateway_lines(self) -> list[dict]:
        if not self.gateway_log.exists():
            return []
        lines = []
        for line in self.gateway_log.read_text(encoding="utf-8").splitlines():
            if line.strip():
                lines.append(json.loads(line))
        return lines

    def rebuild_invocations(self) -> list[list[str]]:
        return [line["argv"] for line in self.gateway_lines() if "argv" in line]

    def audit_docs(self, *, kind: str | None = None, ops_empty: bool | None = None) -> list[dict]:
        out = []
        for call in self.admin_calls:
            doc = call["doc"]
            if kind is not None and doc.get("kind") != kind:
                continue
            if ops_empty is not None and bool(doc.get("ops")) != (not ops_empty):
                continue
            out.append(doc)
        return out

    async def plan(self, ops: list[dict]) -> str:
        response = await self.client.post(
            "/api/change/plan", json={"ops": ops, "reason": "测试统计时区"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        token = body.get("change_token")
        self.assertTrue(token, body)
        return token

    @staticmethod
    def timezone_ops(value: str) -> list[dict]:
        return [{"op": "setting.upsert", "key": "usage.day_offset", "value": value}]

    async def wait_for_rebuild_start(self, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.rebuild_invocations():
                return True
            await asyncio.sleep(0.02)
        return bool(self.rebuild_invocations())


class UsageTimezoneAutoRebuildTests(UsageTimezoneRebuildApiBase):
    async def test_apply_timezone_change_reloads_then_rebuilds_with_audit_and_rebuild_payload(
        self,
    ) -> None:
        self.set_rebuild(offset_minutes=-300, events=3)
        token = await self.plan(self.timezone_ops("-05:00"))
        response = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertTrue(body["reload"]["ok"])
        self.assertEqual(body["reload"]["called"], True)
        rebuild = body.get("rebuild")
        self.assertIsInstance(rebuild, dict, "统计时区保存后的响应顶层必须带 rebuild 对象")
        self.assertEqual(set(rebuild) >= {"required", "attempted", "ok", "detail", "offset_minutes", "timezone_label", "events"}, True, rebuild)
        self.assertTrue(rebuild["required"])
        self.assertTrue(rebuild["attempted"])
        self.assertTrue(rebuild["ok"])
        self.assertEqual(rebuild["offset_minutes"], -300)
        self.assertEqual(rebuild["timezone_label"], "UTC-05:00")
        self.assertEqual(rebuild["events"], 3)

        # 先重载、再重建；命令参数复用既有 admin rebuild-usage-daily，不传 --backup-dir
        kinds = [("reload" if line.get("kind") == "reload" else "rebuild") for line in self.gateway_lines()]
        self.assertEqual(kinds, ["reload", "rebuild"])
        invocations = self.rebuild_invocations()
        self.assertEqual(len(invocations), 1)
        argv = invocations[0]
        self.assertEqual(argv[:2], ["admin", "rebuild-usage-daily"])
        self.assertIn("--registry", argv)
        self.assertEqual(argv[argv.index("--registry") + 1], str(self.registry))
        self.assertIn("--usage", argv)
        self.assertEqual(argv[argv.index("--usage") + 1], str(self.usage))
        self.assertNotIn("--backup-dir", argv)
        self.assertNotIn("--plan", argv)
        self.assertEqual(self.registry_offset(), "-05:00")
        self.assertEqual(self.usage_meta_offset(), "-300")

        # 审计三行：setting.upsert 落库 + 自动重载 + 重建（kind=config、空 ops）
        reload_docs = [doc for doc in self.audit_docs(kind="reload")]
        self.assertEqual(len(reload_docs), 1)
        self.assertEqual(reload_docs[0]["outcome"], "ok")
        rebuild_docs = [doc for doc in self.audit_docs(kind="config", ops_empty=True)]
        self.assertEqual(len(rebuild_docs), 1, self.admin_calls)
        audit = rebuild_docs[0]
        self.assertEqual(audit["ops"], [])
        self.assertEqual(audit["outcome"], "ok")
        self.assertEqual(audit["reason"], f"统计时区变更后自动重建用量日汇总（{body['change_id']}）")
        audit_detail = str(audit.get("detail") or "")
        self.assertTrue("UTC-05:00" in audit_detail or "-300" in audit_detail, audit_detail)
        self.assertIn("3", audit_detail)
        applied_docs = [
            call["doc"]
            for call in self.admin_calls
            if not call["plan_only"]
            and not call["doc"].get("kind")
            and any(isinstance(op, dict) and op.get("op") == "setting.upsert" for op in call["doc"].get("ops") or [])
        ]
        self.assertEqual(len(applied_docs), 1)

        zone = await self.client.get("/api/system/usage-timezone")
        self.assertEqual(zone.status_code, 200, zone.text)
        zone_body = zone.json()
        self.assertIs(zone_body["rebuilding"], False)
        self.assertEqual(zone_body["stored_offset_minutes"], -300)
        self.assertFalse(zone_body["rebuild_required"])

        aggregate = await self.client.get(
            "/api/usage/aggregate?from_day=2026-12-30&to_day=2026-12-30&group_by=org"
        )
        self.assertEqual(aggregate.status_code, 200, aggregate.text)
        self.assertEqual(aggregate.json()["timezone_label"], "UTC-05:00")
        self.assertEqual(aggregate.json()["totals"]["calls"], 3)

    async def test_apply_other_change_keeps_response_without_rebuild_and_no_command(self) -> None:
        token = await self.plan(
            [{"op": "provider.upsert", "id": "p-new", "name": "New", "credential_ref": "NEW_KEY", "enabled": True}]
        )
        response = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertNotIn("rebuild", body, "非统计时区变更的响应形状不变")
        self.assertEqual(self.rebuild_invocations(), [])
        self.assertEqual(self.reload_calls, 0)

    async def test_apply_reload_failure_skips_rebuild_and_reports_attempted_false(self) -> None:
        self.set_rebuild(offset_minutes=-300, events=3)
        self.reload_result = {
            "called": True,
            "ok": False,
            "detail": "网关仍在用旧快照，重载被拦",
        }
        token = await self.plan(self.timezone_ops("-05:00"))
        response = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(body["reload"]["ok"], False)
        rebuild = body.get("rebuild")
        self.assertIsInstance(rebuild, dict, body)
        self.assertIs(rebuild["attempted"], False)
        self.assertIs(rebuild["ok"], False)
        rebuild_detail = str(rebuild.get("detail") or "")
        self.assertTrue("未重载" in rebuild_detail or "重载失败" in rebuild_detail, rebuild_detail)
        self.assertEqual(self.rebuild_invocations(), [], "重载失败必须跳过重建，避免新旧口径混合")
        self.assertEqual(self.registry_offset(), "-05:00")
        self.assertEqual(self.usage_meta_offset(), "480")
        zone = await self.client.get("/api/system/usage-timezone")
        self.assertTrue(zone.json()["rebuild_required"])
        self.assertIs(zone.json()["rebuilding"], False)

    async def test_apply_rebuild_audit_write_failure_does_not_hide_rebuild_result(self) -> None:
        self.fail_rebuild_audit = True
        self.set_rebuild(offset_minutes=-300, events=3)
        token = await self.plan(self.timezone_ops("-05:00"))
        response = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        rebuild = body.get("rebuild")
        self.assertIsInstance(rebuild, dict, body)
        self.assertTrue(rebuild["ok"], "审计写失败不能影响重建结果")
        self.assertEqual(rebuild["events"], 3)
        self.assertEqual(len(self.rebuild_invocations()), 1)

    async def test_concurrent_timezone_save_and_retry_return_409_while_rebuilding(self) -> None:
        self.set_rebuild(offset_minutes=-300, events=3, sleep=0.8)
        token1 = await self.plan(self.timezone_ops("-05:00"))
        token2 = await self.plan(self.timezone_ops("+09:00"))
        task = asyncio.create_task(
            self.client.post("/api/change/apply", json={"change_token": token1})
        )
        try:
            started = await self.wait_for_rebuild_start(timeout=3.0)
            self.assertTrue(started, "统计时区保存后没有启动重建子进程")
            self.assertTrue(task.done() is False, "重建期间请求应同步等待，尚未返回")

            zone = await self.client.get("/api/system/usage-timezone")
            self.assertEqual(zone.status_code, 200, zone.text)
            self.assertIs(zone.json()["rebuilding"], True)
            self.assertTrue(zone.json()["rebuild_required"])

            status_tool = chat_tools.dispatch("usage_timezone_status", {}, role="platform_admin")
            self.assertTrue(status_tool.get("ok"), status_tool)
            self.assertIs(status_tool.get("rebuilding"), True)
            self.assertIn("重试", json.dumps(status_tool, ensure_ascii=False))

            proposal = chat_write.propose("usage_rebuild", {})
            self.assertTrue(proposal.get("ok"), proposal)
            self.assertIs(proposal["prefill"].get("rebuilding"), True, proposal)

            # 并发第二个统计时区变更：409，不落库、不重载、不重建
            blocked = await self.client.post("/api/change/apply", json={"change_token": token2})
            self.assertEqual(blocked.status_code, 409, blocked.text)
            self.assertEqual(blocked.json()["error"], "usage_change_in_progress")
            self.assertEqual(self.registry_offset(), "-05:00")
            self.assertEqual(len(self.rebuild_invocations()), 1)
            self.assertEqual(len(self.audit_docs(kind="reload")), 1)

            # 并发重试入口同样 409
            blocked_retry = await self.client.post("/api/system/usage-rebuild")
            self.assertEqual(blocked_retry.status_code, 409, blocked_retry.text)
            self.assertEqual(blocked_retry.json()["error"], "usage_change_in_progress")
            self.assertEqual(len(self.rebuild_invocations()), 1)

            # 非统计时区变更不受这把锁影响
            other_token = await self.plan(
                [{"op": "provider.upsert", "id": "p-during", "name": "During", "credential_ref": "DURING_KEY", "enabled": True}]
            )
            other = await self.client.post("/api/change/apply", json={"change_token": other_token})
            self.assertEqual(other.status_code, 200, other.text)
            self.assertNotIn("rebuild", other.json())
            self.assertEqual(self.registry_offset(), "-05:00")
            self.assertEqual(len(self.rebuild_invocations()), 1)

            # 重建期间查询失败关闭，只报需重建错误，不返回旧口径数据
            summary = await self.client.get(
                "/api/usage/aggregate?from_day=2026-12-30&to_day=2026-12-30&group_by=org"
            )
            self.assertEqual(summary.status_code, 503, summary.text)
            body = summary.json()
            self.assertEqual(body["error"], "usage_summary_rebuild_required")
            self.assertIn(RETRY_MESSAGE, body.get("detail", ""))
            self.assertNotIn("totals", body)
            self.assertNotIn("rows", body)

            applied = await asyncio.wait_for(task, timeout=5.0)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertTrue(applied.json()["rebuild"]["ok"])
        zone_after = await self.client.get("/api/system/usage-timezone")
        self.assertIs(zone_after.json()["rebuilding"], False)
        self.assertFalse(zone_after.json()["rebuild_required"])
        self.assertEqual(self.registry_offset(), "-05:00")

        # 锁释放后可重试：幂等重载再重建，结果一致
        self.set_rebuild(offset_minutes=-300, events=3)
        retried = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertTrue(retried.json()["ok"])

    async def test_summary_error_message_guides_retry_without_manual_command(self) -> None:
        self._set_registry_offset("-05:00")
        with self.assertRaises(usage_summary.UsageSummaryError) as ctx:
            usage_summary.aggregate(
                self.usage,
                window_days=1,
                group_by="org",
                offset_minutes=usage_summary.reporting_offset_minutes(self.registry),
            )
        self.assertEqual(ctx.exception.code, "usage_summary_rebuild_required")
        self.assertIn(RETRY_MESSAGE, str(ctx.exception.detail or ""))
        self.assertNotIn("admin rebuild-usage-daily", str(ctx.exception.detail or ""))

        response = await self.client.get("/api/usage/summary?window_days=1")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"], "usage_summary_rebuild_required")
        self.assertIn(RETRY_MESSAGE, response.json().get("detail", ""))
        self.assertNotIn("admin rebuild-usage-daily", response.text)

        for tool_name in ("usage_summary", "usage_unpriced"):
            result = chat_tools.dispatch(tool_name, {"window_days": 1}, role="platform_admin")
            self.assertFalse(result.get("ok"), (tool_name, result))
            self.assertIn(RETRY_MESSAGE, result.get("error", ""), (tool_name, result))
            self.assertNotIn("admin rebuild-usage-daily", json.dumps(result, ensure_ascii=False))

    async def test_retry_endpoint_reloads_then_rebuilds_and_audits(self) -> None:
        self._set_registry_offset("-05:00")
        self.set_rebuild(offset_minutes=-300, events=3)
        response = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body["ok"], True)
        self.assertTrue(body["reload"]["ok"])
        self.assertTrue(body["rebuild"]["attempted"])
        self.assertTrue(body["rebuild"]["ok"])
        self.assertEqual(body["rebuild"]["offset_minutes"], -300)
        self.assertEqual(body["rebuild"]["timezone_label"], "UTC-05:00")
        self.assertEqual(body["rebuild"]["events"], 3)

        kinds = [("reload" if line.get("kind") == "reload" else "rebuild") for line in self.gateway_lines()]
        self.assertEqual(kinds, ["reload", "rebuild"])
        self.assertEqual(len(self.audit_docs(kind="reload")), 1)
        rebuild_docs = self.audit_docs(kind="config", ops_empty=True)
        self.assertEqual(len(rebuild_docs), 1)
        self.assertEqual(rebuild_docs[0]["reason"], "重试重建用量日汇总")
        self.assertEqual(rebuild_docs[0]["outcome"], "ok")
        self.assertEqual(rebuild_docs[0]["ops"], [])
        retry_detail = str(rebuild_docs[0].get("detail") or "")
        self.assertTrue("UTC-05:00" in retry_detail or "-300" in retry_detail, retry_detail)

        zone = await self.client.get("/api/system/usage-timezone")
        self.assertFalse(zone.json()["rebuild_required"])
        self.assertEqual(zone.json()["stored_offset_minutes"], -300)

    async def test_retry_endpoint_rebuild_failure_then_success_is_consistent(self) -> None:
        self._set_registry_offset("-05:00")
        self.set_rebuild(error=REBUILD_UNAVAILABLE, exit_code=1)
        failed = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(failed.status_code, 200, failed.text)
        body = failed.json()
        self.assertIs(body["ok"], False)
        self.assertEqual(body.get("error"), "usage_rebuild_failed")
        self.assertTrue(body["reload"]["ok"])
        self.assertIs(body["rebuild"]["attempted"], True)
        self.assertIs(body["rebuild"]["ok"], False)
        self.assertIn(REBUILD_UNAVAILABLE, str(body["rebuild"].get("detail") or ""))
        self.assertEqual(self.usage_meta_offset(), "480")
        failed_audits = self.audit_docs(kind="config", ops_empty=True)
        self.assertEqual(len(failed_audits), 1)
        self.assertEqual(failed_audits[0]["outcome"], "failed")
        self.assertEqual(failed_audits[0]["reason"], "重试重建用量日汇总")
        self.assertIn(REBUILD_UNAVAILABLE, str(failed_audits[0].get("detail") or ""))
        zone = await self.client.get("/api/system/usage-timezone")
        self.assertTrue(zone.json()["rebuild_required"])
        summary = await self.client.get(
            "/api/usage/aggregate?from_day=2026-12-30&to_day=2026-12-30&group_by=org"
        )
        self.assertEqual(summary.status_code, 503)
        self.assertEqual(summary.json()["error"], "usage_summary_rebuild_required")

        # 恢复条件后重试成功，重复重试结果一致
        self.set_rebuild(offset_minutes=-300, events=3)
        first = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(first.status_code, 200, first.text)
        first_body = first.json()
        self.assertIs(first_body["ok"], True)
        self.assertTrue(first_body["rebuild"]["ok"])
        self.assertEqual(first_body["rebuild"]["events"], 3)
        self.assertEqual(self.usage_meta_offset(), "-300")
        zone_after = await self.client.get("/api/system/usage-timezone")
        self.assertFalse(zone_after.json()["rebuild_required"])
        aggregate = await self.client.get(
            "/api/usage/aggregate?from_day=2026-12-30&to_day=2026-12-30&group_by=org"
        )
        self.assertEqual(aggregate.status_code, 200, aggregate.text)
        self.assertEqual(aggregate.json()["timezone_label"], "UTC-05:00")
        self.assertEqual(aggregate.json()["totals"]["calls"], 3)

        second = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(second.status_code, 200, second.text)
        second_body = second.json()
        for key in ("required", "attempted", "ok", "offset_minutes", "timezone_label", "events"):
            self.assertEqual(second_body["rebuild"][key], first_body["rebuild"][key], key)
        self.assertEqual(self.usage_meta_offset(), "-300")
        ok_audits = [doc for doc in self.audit_docs(kind="config", ops_empty=True) if doc.get("outcome") == "ok"]
        self.assertEqual(len(ok_audits), 2)
        self.assertTrue(all(doc["reason"] == "重试重建用量日汇总" for doc in ok_audits))

    async def test_retry_endpoint_reload_failure_reports_not_ok_without_rebuild(self) -> None:
        self._set_registry_offset("-05:00")
        self.reload_result = {"called": True, "ok": False, "detail": "网关不可达"}
        response = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body["ok"], False)
        self.assertEqual(body.get("error"), "usage_rebuild_failed")
        self.assertFalse(body["reload"]["ok"])
        self.assertIs(body["rebuild"]["attempted"], False)
        self.assertIs(body["rebuild"]["ok"], False)
        retry_reload_detail = str(body["rebuild"].get("detail") or "")
        self.assertTrue("未重载" in retry_reload_detail or "重载失败" in retry_reload_detail, retry_reload_detail)
        self.assertEqual(self.rebuild_invocations(), [])

    async def test_retry_endpoint_missing_config_returns_503_codes(self) -> None:
        with mock.patch.object(main, "GATEWAY_BIN", ""):
            no_bin = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(no_bin.status_code, 503, no_bin.text)
        self.assertEqual(no_bin.json()["error"], "apply_binary_not_configured")

        with mock.patch.object(main, "REGISTRY_DB", ""):
            no_registry = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(no_registry.status_code, 503, no_registry.text)
        self.assertEqual(no_registry.json()["error"], "registry_not_configured")

        with mock.patch.object(main, "USAGE_DB", ""):
            no_usage = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(no_usage.status_code, 503, no_usage.text)
        self.assertEqual(no_usage.json()["error"], "usage_db_not_configured")

    async def test_retry_endpoint_requires_config_write_permission(self) -> None:
        self._set_registry_offset("-05:00")
        self.set_rebuild(offset_minutes=-300, events=3)
        for role in ("internal_readonly", "cost_admin"):
            self.role = role
            denied = await self.client.post("/api/system/usage-rebuild")
            self.assertEqual(denied.status_code, 403, (role, denied.text))
            self.assertEqual(denied.json()["error"], "forbidden")
        self.role = "ops"
        allowed = await self.client.post("/api/system/usage-rebuild")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertIs(allowed.json()["ok"], True)
        self.assertEqual(self.reload_calls, 1)

    async def test_plan_timezone_change_dry_run_changes_nothing(self) -> None:
        before_settings = self.registry_offset()
        before_meta = self.usage_meta_offset()
        response = await self.client.post(
            "/api/change/plan", json={"ops": self.timezone_ops("-05:00"), "reason": "只看变更"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["report"]["ok"])
        self.assertEqual(self.registry_offset(), before_settings)
        self.assertEqual(self.usage_meta_offset(), before_meta)
        self.assertEqual(self.reload_calls, 0)
        self.assertEqual(self.rebuild_invocations(), [])
        self.assertEqual(self.audit_docs(kind="config", ops_empty=True), [])

    async def test_chat_timezone_form_prefill_validation_unchanged(self) -> None:
        proposed = chat_write.propose("setting_upsert", {})
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(proposed["prefill"]["key"], "usage.day_offset")
        self.assertIn("current", proposed["prefill"])
        self.assertIn("stored", proposed["prefill"])
        self.assertTrue(
            chat_write.validate_values("setting_upsert", {"key": "usage.day_offset", "value": "+99:00"})
        )
        self.assertEqual(
            chat_write.validate_values("setting_upsert", {"key": "usage.day_offset", "value": "+08:00"}),
            [],
        )

    async def test_chat_propose_usage_rebuild_form_prefill_and_no_write(self) -> None:
        before_settings = self.registry_offset()
        before_meta = self.usage_meta_offset()
        calls_before = len(self.admin_calls)
        proposed = chat_write.propose("usage_rebuild", {})
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(proposed["kind"], "usage_rebuild")
        self.assertEqual(proposed["form"]["action"], "plan_usage_rebuild")
        self.assertIn("先重载网关再按当前统计时区重建，不改时区", proposed["form"]["description"])
        self.assertIs(proposed["prefill"].get("rebuilding"), False)
        self.assertIs(proposed["prefill"].get("rebuild_required"), False)
        text = json.dumps(proposed, ensure_ascii=False)
        self.assertIn("UTC+08:00", text)
        self.assertEqual(self.registry_offset(), before_settings)
        self.assertEqual(self.usage_meta_offset(), before_meta)
        self.assertEqual(len(self.admin_calls), calls_before)
        self.assertEqual(self.rebuild_invocations(), [])

        # 配置与实况不一致时预填体现待重建
        conn = sqlite3.connect(self.usage)
        conn.execute("UPDATE usage_meta SET value = '0' WHERE key = 'day_offset_minutes'")
        conn.commit()
        conn.close()
        pending = chat_write.propose("usage_rebuild", {})
        self.assertTrue(pending.get("ok"), pending)
        self.assertIs(pending["prefill"].get("rebuild_required"), True)
        self.assertIn("UTC", json.dumps(pending, ensure_ascii=False))

    async def test_chat_usage_rebuild_permission_mapping_and_tool_roles(self) -> None:
        self.assertEqual(perm.WRITE_KIND_ACTIONS.get("usage_rebuild"), "config.write")
        self.assertEqual(perm.tool_action("propose_usage_rebuild"), "config.write")
        self.assertIn("usage_rebuild", chat_write.WRITE_KINDS)
        for role, allowed in (
            ("platform_admin", True),
            ("ops", True),
            ("cost_admin", False),
            ("internal_readonly", False),
        ):
            self.assertEqual(chat_routes._tool_allowed(role, "propose_usage_rebuild", {}), allowed, role)
            if not allowed:
                denied = chat_routes.run_tool("propose_usage_rebuild", {}, role=role)
                self.assertFalse(denied.get("ok"), (role, denied))
                self.assertIn("没有该工具权限", denied.get("error", ""))
        admin_names = [item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")]
        self.assertIn("propose_usage_rebuild", admin_names)
        readonly_names = [item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")]
        self.assertNotIn("propose_usage_rebuild", readonly_names)

    async def test_chat_usage_timezone_status_reports_rebuilding_and_retry_hint(self) -> None:
        result = chat_tools.dispatch("usage_timezone_status", {}, role="platform_admin")
        self.assertTrue(result.get("ok"), result)
        self.assertIs(result.get("rebuilding"), False)
        self.assertFalse(result.get("rebuild_required"))
        text = json.dumps(result, ensure_ascii=False)
        self.assertIn("重试", text)
        self.assertNotIn("admin rebuild-usage-daily", text)


if __name__ == "__main__":
    unittest.main()
