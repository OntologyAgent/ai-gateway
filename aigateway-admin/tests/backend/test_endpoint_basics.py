"""议题 #204：接入点基础字段、正整数上限、新增/修改编号语义与详情查询口径的验收守卫。

覆盖：
- AC-1：接入点基础字段必填/枚举/数值校验并按字段返回错误；上下文窗口与输出上限必须为正整数
  （0、负数、非数字被拒；现状无自定义上限，i64 范围内的整数照常通过管理面校验，超出 i64
  的可解析整数范围由网关变更文档解析阶段拒绝，见 gateway/tests/endpoint_basics.rs）；
  不存在编号按新增语义预填默认值，已存在编号整行预填；合法变更预览不写库，取消零变化。
- AC-2：本文件只核对两线共用 endpoint.upsert / endpoint.disable 操作与表单字段；
  启停/排序规则、只读拒绝与重载后顺序归 #70 测试（test_endpoint_control.py / endpoint_control.rs）。
- AC-3：/api/endpoints 与对话 list_endpoints 读同一登记库、字段口径一致（含停用线路与上下限字段）；
  不存在接入点在停用入口被拒（预填报「没有这个接入点」）且零变化。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.prefills import config_prefills as cp

VALID_ENDPOINT = {
    "id": "verify-204-ep",
    "provider_id": "kimi",
    "model_name": "verify-204-model",
    "native_format": "openai_chat",
    "upstream_model": "verify-204-model",
    "base_url": "https://example.test/v1",
    "model_kind": "chat",
    "priority": "100",
    "enabled": "true",
}

REGISTRY_DDL = """
CREATE TABLE providers (
    id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
    logo TEXT, logo_color TEXT, type TEXT, website TEXT, api_key_url TEXT,
    sort_order INTEGER, credential_hint TEXT, credential_fingerprint TEXT
);
CREATE TABLE endpoints (
    id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
    upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER,
    enabled INTEGER, model_version TEXT, context_window INTEGER,
    max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT
);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE admin_changes (
    change_id TEXT PRIMARY KEY, ts TEXT, actor TEXT, source_ip TEXT, reason TEXT,
    result TEXT, ops_json TEXT, category TEXT, scope TEXT, detail TEXT, changes_json TEXT
);
INSERT INTO providers VALUES (
    'deepseek','DeepSeek','DEEPSEEK_API_KEY',0,'logo.svg','#4d6bfe','deepseek',
    'https://www.deepseek.com','https://platform.deepseek.com/api_keys',5,'sk-…abcd','fp1'
);
INSERT INTO providers VALUES ('kimi','Kimi','KIMI_API_KEY',1,'','','kimi','','',NULL,'','');
INSERT INTO endpoints VALUES (
    'e-off','deepseek','deepseek-v4','anthropic_messages','deepseek-v4','https://api.deepseek.com/anthropic',
    'chat',10,0,'2026-12-01',64000,8192,'["text","image"]','["low","high"]','high'
);
INSERT INTO endpoints VALUES (
    'e-on','kimi','kimi-k3','openai_chat','kimi-k3','https://api.kimi.com/v1',
    'chat',100,1,NULL,NULL,NULL,NULL,NULL,NULL
);
INSERT INTO settings(key, value) VALUES ('usage.day_offset', '+08:00');
"""


def _field_errors(kind: str, values: dict) -> dict[str, str]:
    from server.chat.validation import validate_detailed

    errors = validate_detailed(kind, values, chat_write.WRITE_KINDS)
    return {item["field"]: item["message"] for item in errors}


class EndpointBasicsUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        conn = sqlite3.connect(self.registry)
        conn.executescript(REGISTRY_DDL)
        conn.commit()
        conn.close()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _snapshot(self) -> list[tuple]:
        conn = sqlite3.connect(self.registry)
        try:
            return conn.execute("SELECT * FROM endpoints ORDER BY id").fetchall()
        finally:
            conn.close()

    def test_ac1_endpoint_base_fields_validate_required_enum_number_and_bounds(self):
        self.assertEqual(chat_write.validate_values("endpoint_upsert", VALID_ENDPOINT), [])

        blank_errors = _field_errors("endpoint_upsert", {})
        for field in (
            "id",
            "provider_id",
            "model_name",
            "native_format",
            "upstream_model",
            "base_url",
            "model_kind",
            "priority",
        ):
            self.assertIn(field, blank_errors, f"缺少必填校验字段 {field}")

        bad_format = _field_errors("endpoint_upsert", {**VALID_ENDPOINT, "native_format": "grpc"})
        self.assertIn("协议面 只能是", bad_format["native_format"])
        bad_url = _field_errors("endpoint_upsert", {**VALID_ENDPOINT, "base_url": "http://example.test/v1"})
        self.assertIn("基础地址 只接受 https，或本机 loopback 的 http", bad_url["base_url"])
        self.assertEqual(
            chat_write.validate_values("endpoint_upsert", {**VALID_ENDPOINT, "base_url": "http://127.0.0.1:9000/v1"}),
            [],
        )

        for key, label in (("context_window", "上下文窗口"), ("max_output_tokens", "输出上限")):
            for bad in ("0", "-1", "-42", "abc", "12.5"):
                with self.subTest(field=key, value=bad):
                    errors = _field_errors("endpoint_upsert", {**VALID_ENDPOINT, key: bad})
                    self.assertEqual(errors.get(key), label + " 要是正整数")
            for good in ("1", "128000", "9223372036854775807"):
                with self.subTest(field=key, value=good):
                    self.assertEqual(
                        chat_write.validate_values("endpoint_upsert", {**VALID_ENDPOINT, key: good}),
                        [],
                        "现状不设自定义上限，可解析整数应通过管理面表单校验",
                    )

    def test_ac1_and_ac3_add_edit_semantics_and_missing_endpoint_disable_rejected(self):
        before = self._snapshot()

        created, err = cp.prefill_endpoint_upsert(
            {
                "id": "verify-204-new",
                "provider_id": "kimi",
                "model_name": "verify-204-model",
                "upstream_model": "verify-204-model",
                "base_url": "https://example.test/v1",
            }
        )
        self.assertIsNone(err, "不存在编号的 upsert 按新增语义预填，不拒绝")
        self.assertEqual(created["id"], "verify-204-new")
        self.assertEqual(created["native_format"], "anthropic_messages")
        self.assertEqual(created["priority"], "100")
        self.assertEqual(created["context_window"], "")
        self.assertEqual(created["max_output_tokens"], "")
        self.assertIs(created["enabled"], True)

        existing, err = cp.prefill_endpoint_upsert({"id": "e-off"})
        self.assertIsNone(err)
        self.assertEqual(existing["id"], "e-off")
        self.assertEqual(existing["provider_id"], "deepseek")
        self.assertEqual(existing["model_name"], "deepseek-v4")
        self.assertEqual(existing["native_format"], "anthropic_messages")
        self.assertEqual(existing["upstream_model"], "deepseek-v4")
        self.assertEqual(existing["base_url"], "https://api.deepseek.com/anthropic")
        self.assertEqual(existing["priority"], 10)
        self.assertEqual(existing["enabled"], 0)
        self.assertEqual(existing["context_window"], 64000)
        self.assertEqual(existing["max_output_tokens"], 8192)

        missing, err = cp.prefill_endpoint_disable({"id": "missing-204"})
        self.assertIsNone(missing)
        self.assertEqual(err, "没有这个接入点：missing-204")
        self.assertEqual(self._snapshot(), before, "拒绝与预填都不写库")

        target, err = cp.prefill_endpoint_disable({"id": "e-off"})
        self.assertIsNone(err)
        self.assertEqual(target["id"], "e-off")
        self.assertEqual(target["enabled"], 0)


class EndpointBasicsApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        conn = sqlite3.connect(self.registry)
        conn.executescript(REGISTRY_DDL)
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
            "CREATE TABLE usage_daily ("
            "day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,"
            "virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER,"
            "calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER,"
            "cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit()
        conn.close()
        self.ctx = {
            "account_id": "acc-204",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s1",
        }
        self.role = "platform_admin"
        self.admin_calls: list[dict] = []

        async def fake_run_admin(doc, plan_only):
            self.admin_calls.append({"doc": json.loads(json.dumps(doc, ensure_ascii=False)), "plan_only": plan_only})
            if plan_only:
                op = (doc.get("ops") or [{}])[0]
                return (
                    0,
                    {
                        "ok": True,
                        "changes": [{"op": op.get("op"), "id": op.get("id")}],
                        "reload_required": True,
                    },
                    None,
                    None,
                )
            return (0, {"ok": True, "changes": [], "reload_required": True}, None, None)

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", new=fake_run_admin),
            mock.patch.object(
                main,
                "_gateway_reload",
                new=mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None}),
            ),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _snapshot(self) -> dict:
        out: dict = {}
        for table in ("endpoints", "admin_changes"):
            conn = sqlite3.connect(self.registry)
            try:
                out[table] = conn.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
            finally:
                conn.close()
        return out

    async def test_ac3_endpoints_api_and_chat_list_endpoints_share_same_fields_including_disabled(self):
        response = await self.client.get("/api/endpoints")
        self.assertEqual(response.status_code, 200, response.text)
        page_rows = {row["id"]: row for row in response.json()["endpoints"]}
        tool_result = chat_tools.tool_list_endpoints({})
        self.assertTrue(tool_result["ok"], tool_result)
        chat_rows = {row["id"]: row for row in tool_result["endpoints"]}

        self.assertEqual(set(page_rows), set(chat_rows), "页面与对话查询看到同一批线路（含停用）")
        self.assertEqual(set(page_rows), {"e-off", "e-on"})
        self.assertIs(page_rows["e-off"]["enabled"], False)
        self.assertIs(chat_rows["e-off"]["enabled"], False)
        for endpoint_id in ("e-off", "e-on"):
            for field in (
                "provider_id",
                "model_name",
                "native_format",
                "upstream_model",
                "base_url",
                "model_kind",
                "priority",
                "enabled",
                "context_window",
                "max_output_tokens",
                "model_version",
                "input_modalities",
                "effort_levels",
                "effort_default",
            ):
                with self.subTest(endpoint=endpoint_id, field=field):
                    self.assertIn(field, page_rows[endpoint_id])
                    self.assertIn(field, chat_rows[endpoint_id])
                    self.assertEqual(page_rows[endpoint_id][field], chat_rows[endpoint_id][field])
        self.assertEqual(page_rows["e-off"]["context_window"], 64000)
        self.assertEqual(page_rows["e-off"]["max_output_tokens"], 8192)
        self.assertEqual(page_rows["e-on"]["context_window"], None)
        self.assertEqual(page_rows["e-on"]["max_output_tokens"], None)

    async def test_ac1_plan_preview_and_cancel_zero_change_and_invalid_bounds_rejected(self):
        before = self._snapshot()
        values = {
            **VALID_ENDPOINT,
            "id": "e-on",
            "context_window": "128000",
            "max_output_tokens": "8192",
        }
        op = {
            "op": "endpoint.upsert",
            "id": "e-on",
            "provider_id": "kimi",
            "model_name": "kimi-k3",
            "native_format": "openai_chat",
            "upstream_model": "kimi-k3",
            "base_url": "https://api.kimi.com/v1",
            "model_kind": "chat",
            "priority": 100,
            "enabled": True,
            "context_window": 128000,
            "max_output_tokens": 8192,
        }
        response = await self.client.post(
            "/api/change/plan",
            json={"ops": [op], "form": {"kind": "endpoint_upsert", "values": values}, "reason": "编辑接入点 e-on"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["report"]["ok"])
        self.assertTrue(body["change_token"])
        self.assertEqual(self.admin_calls[-1]["plan_only"], True)
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"], [op])
        self.assertEqual(self._snapshot(), before, "预览与取消应用都零变化")

        invalid_values = {**values, "context_window": "0", "max_output_tokens": "-5"}
        invalid = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{**op, "context_window": 0, "max_output_tokens": -5}],
                "form": {"kind": "endpoint_upsert", "values": invalid_values},
                "reason": "非法上下限",
            },
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)
        invalid_body = invalid.json()
        self.assertEqual(invalid_body["error"], "form_validation_failed")
        errors = {item["field"]: item["message"] for item in invalid_body["errors"]}
        self.assertEqual(errors["context_window"], "上下文窗口 要是正整数")
        self.assertEqual(errors["max_output_tokens"], "输出上限 要是正整数")
        self.assertEqual(self._snapshot(), before, "非法输入被拒且零变化")
        self.assertEqual(len(self.admin_calls), 1, "表单校验失败不进入网关计划")
