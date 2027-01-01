"""议题 #40：系统信息页库结构展示与写前拦截的管理面接口单测。

覆盖：
- AC-3 / AC-4：预览和提交遇到结构不匹配时把网关报告的明确原因带给前端（含预览通过后提交被拒）。
- AC-6：`/api/gateway/schema` 与对话工具 `schema_status` 沿用 `system.read`，只允许内部四角色读取。
"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm


SCHEMA_BODY = {
    "registry": {
        "configured": True,
        "error": None,
        "compatible": True,
        "user_version": 0,
        "fingerprint": "0123456789abcdef",
        "required": [{"name": "providers", "columns": ["id", "name", "credential_ref", "enabled"]}],
        "tables": [{"name": "providers", "columns": ["id", "name", "credential_ref", "enabled"]}],
        "missing": [],
        "migration_version": 11,
        "last_migration_at": "2026-12-27T08:00:00Z",
    },
    "keys": {
        "configured": True,
        "error": None,
        "compatible": True,
        "user_version": 0,
        "fingerprint": "fedcba9876543210",
        "required": [{"name": "virtual_keys", "columns": ["id", "tenant_id", "key_hash", "enabled"]}],
        "tables": [{"name": "virtual_keys", "columns": ["id", "tenant_id", "key_hash", "enabled"]}],
        "missing": [],
        "migration_version": 13,
        "last_migration_at": "2026-12-27T09:15:00Z",
    },
    "write_allowed": True,
}

REGISTRY_BLOCKED_ERROR = "登记库结构与本二进制不匹配，已禁止写入（缺：endpoints.max_output_tokens）"
KEYS_BLOCKED_ERROR = "身份库结构与本二进制不匹配，已禁止写入（缺：users、agents.kill_switch）"


class ChangeSchemaMismatchRouteTests(unittest.IsolatedAsyncioTestCase):
    """预览与提交失败时把 report.errors 的原因带到 response.detail。"""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        for path in (self.registry, self.keys, self.usage):
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY)")
            conn.commit()
            conn.close()
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.plan_result = (0, {"ok": True, "changes": [{"op": "setting.upsert", "key": "usage.day_offset"}], "reload_required": False}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [], "reload_required": False}, None, None)
        self.calls: list[tuple[dict, bool]] = []

        async def fake_run_admin(doc, plan_only):
            self.calls.append((doc, plan_only))
            return self.plan_result if plan_only else self.apply_result

        async def fake_gateway_reload():
            return {"called": True, "ok": True, "detail": None}

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _report(self, error: str, mode: str) -> dict:
        return {
            "ok": False,
            "mode": mode,
            "change_id": "c_schema_mismatch",
            "replayed": False,
            "exit_code": 4,
            "changes": [],
            "errors": [error],
            "reload_required": False,
            "write_blocked": "schema_mismatch",
        }

    def _assert_readable_identity_reason(self, text: str) -> None:
        """#200 AC-3：身份数据不可读的拒绝原因须为可读中文，说明影响面算不出来且不能确认停用。"""
        self.assertRegex(text, r"[\u4e00-\u9fff]", text)
        for code in ("keys_store_not_configured", "keys_store_unreadable", "schema_mismatch"):
            self.assertNotIn(code, text, f"不得暴露内部标识 {code}：{text}")
        self.assertRegex(text, r"身份(数据|库)|组织[^。；\n]{0,12}成员[^。；\n]{0,12}密钥", text)
        self.assertIn("影响面", text)
        self.assertRegex(text, r"算不出|无法计算|无法估算|算不了|不可用|没法", text)
        self.assertRegex(text, r"(不能|不可|无法|不允许|不给)[^。；\n]{0,10}确认", text)
        self.assertIn("停用", text)

    async def test_plan_schema_mismatch_returns_detail_write_blocked_and_report(self):
        cases = [
            (
                "registry",
                [{"op": "provider.upsert", "id": "px", "name": "P", "credential_ref": "PX_API_KEY", "enabled": True}],
                REGISTRY_BLOCKED_ERROR,
            ),
            (
                "keys",
                [{"op": "org.upsert", "id": "o2", "tenant_id": "t1", "kind": "external", "enabled": True}],
                KEYS_BLOCKED_ERROR,
            ),
        ]
        for store, ops, error in cases:
            with self.subTest(store=store):
                report = self._report(error, "plan")
                self.plan_result = (4, report, "", None)
                response = await self.client.post(
                    "/api/change/plan", json={"ops": ops, "reason": "结构守卫测试"}
                )
                self.assertEqual(response.status_code, 500, response.text)
                body = response.json()
                self.assertEqual(body["error"], "plan_failed")
                self.assertEqual(body["write_blocked"], "schema_mismatch")
                self.assertEqual(body["report"], report)
                self.assertEqual(body["exit_code"], 4)
                if store == "keys":
                    # #200 ②：身份库结构不匹配的拒绝映射为可读中文原因，保留既有字段与状态码
                    self._assert_readable_identity_reason(body["detail"])
                else:
                    self.assertEqual(body["detail"], error)
                self.assertEqual(self.calls[-1][1], True)

    async def test_apply_schema_mismatch_after_successful_preview_surfaces_report_errors(self):
        """预览通过拿到变更令牌后库被改坏：提交仍被拒，detail 是网关报告的明确原因。"""
        cases = [
            (
                "registry",
                [{"op": "provider.upsert", "id": "px", "name": "P", "credential_ref": "PX_API_KEY", "enabled": True}],
                REGISTRY_BLOCKED_ERROR,
            ),
            (
                "keys",
                [{"op": "org.upsert", "id": "o2", "tenant_id": "t1", "kind": "external", "enabled": True}],
                KEYS_BLOCKED_ERROR,
            ),
        ]
        for store, ops, error in cases:
            with self.subTest(store=store):
                main._plans.clear()
                self.plan_result = (0, {"ok": True, "changes": [{"op": "setting.upsert", "key": "usage.day_offset"}], "reload_required": False}, None, None)
                planned = await self.client.post(
                    "/api/change/plan", json={"ops": ops, "reason": "预览时结构正常"}
                )
                self.assertEqual(planned.status_code, 200, planned.text)
                token = planned.json()["change_token"]
                self.assertTrue(token)

                report = self._report(error, "apply")
                self.apply_result = (4, report, "exit 4", None)
                applied = await self.client.post("/api/change/apply", json={"change_token": token})
                self.assertEqual(applied.status_code, 500, applied.text)
                body = applied.json()
                self.assertEqual(body["exit_code"], 4)
                self.assertEqual(body["report"], report)
                if store == "keys" and body["detail"] != error:
                    # #200 ②：若共享错误映射覆盖提交阶段，原因须为可读中文；否则保留网关报告原文
                    self._assert_readable_identity_reason(body["detail"])
                else:
                    self.assertEqual(body["detail"], error)
                self.assertEqual(body["reload"], {"called": False, "ok": None, "detail": None})
                self.assertIn(token, main._plans, "被拒的提交不应消费变更令牌")
                self.assertFalse(main._plans[token]["used"])
                main._gateway_reload.assert_not_awaited()

    async def test_apply_blocked_without_structured_report_keeps_existing_detail(self):
        """report 为空或没有 errors 时保留原错误提示，不崩溃也不丢原因。"""
        token_doc = {"change_id": "c_fallback", "ops": [{"op": "setting.upsert"}]}
        cases = [
            ("none_report", (4, None, "apply_output_not_json", None), "apply_output_not_json"),
            ("empty_errors", (4, {"ok": True, "errors": []}, "stderr detail", None), "stderr detail"),
            ("missing_errors", (4, {"ok": False}, "stderr detail", None), "stderr detail"),
        ]
        for name, result, expected_detail in cases:
            with self.subTest(case=name):
                main._plans.clear()
                main._plans["tok"] = {
                    "doc": token_doc,
                    "expires_at": time.time() + 60,
                    "used": False,
                }
                self.apply_result = result
                response = await self.client.post(
                    "/api/change/apply", json={"change_token": "tok"}
                )
                self.assertEqual(response.status_code, 500, response.text)
                body = response.json()
                self.assertEqual(body["detail"], expected_detail)
                self.assertEqual(body["report"], result[1])


class SchemaPermissionTests(unittest.TestCase):
    """AC-6：路由、对话工具与权限矩阵里的库结构读取都归 system.read。"""

    def test_schema_route_tool_and_matrix_bound_to_system_read(self):
        self.assertEqual(
            perm.classify_route("GET", "/api/gateway/schema"),
            ("action", "system.read"),
        )
        self.assertEqual(perm.tool_action("schema_status"), "system.read")

        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            decision = perm.evaluate(role, "system.read")
            self.assertTrue(decision.allowed, role)
            self.assertEqual(decision.scope, "tenant", role)

        for role in ("internal_member", "org_admin", "org_member"):
            for bound in (False, True):
                decision = perm.evaluate(role, "system.read", bound=bound)
                self.assertFalse(decision.allowed, (role, bound))
            self.assertEqual(perm.MATRIX_ZH["system.read"][role], "禁止", role)


class SchemaRouteGuardTests(unittest.IsolatedAsyncioTestCase):
    """AC-6：`GET /api/gateway/schema` 对有权限的内部角色放行，对外部组织账号与内部成员拒绝。"""

    async def asyncSetUp(self):
        self.role = "platform_admin"
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
            "must_change_password": False,
        }
        self.patches = [
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()

    def gateway_client(self, handler):
        return mock.patch.object(
            main,
            "_gateway_client",
            side_effect=lambda timeout=10.0: httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ),
        )

    async def test_allowed_roles_can_read_schema(self):
        called = []

        def handler(request: httpx.Request) -> httpx.Response:
            called.append(str(request.url))
            self.assertEqual(request.headers.get("authorization"), "Bearer gw-admin-token")
            return httpx.Response(200, json=SCHEMA_BODY)

        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            with self.subTest(role=role):
                self.role = role
                called.clear()
                with self.gateway_client(handler):
                    response = await self.client.get("/api/gateway/schema")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), SCHEMA_BODY)
                self.assertEqual(called, ["http://127.0.0.1:18080/admin/schema"])

    async def test_denied_roles_get_403_without_calling_gateway(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("无权限角色不得请求网关")

        for role in ("internal_member", "org_admin", "org_member"):
            with self.subTest(role=role):
                self.role = role
                with self.gateway_client(handler):
                    response = await self.client.get("/api/gateway/schema")
                self.assertEqual(response.status_code, 403, response.text)
                body = response.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "system.read")


if __name__ == "__main__":
    unittest.main()
