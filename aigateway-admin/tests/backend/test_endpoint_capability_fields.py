"""议题 #198 接入点多模态能力与思考强度登记：两线校验、清空、读回与不参与选路回归。

覆盖：
- AC-1：服务端表单校验接受文本/数组两种形态并归一；非法模态、缺 text、重复思考档位、
  档位形状/上限、默认档位越界按字段拒绝且不静默去重；`/api/change/plan` 共用同一校验；
  接入点列表接口按落库顺序返回输入模态、思考档位与默认档位（未登记/空档位/有值三态不混）。
- AC-2：能力字段留空/清空可保存（整行替换靠省略键、空档位数组原样保留）；无配置写权限被拒
  且零变化；三列不参与选路、协议转换与计费（静态守卫 + 网关已有展示列测试）。
"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main

VALID_ENDPOINT = {
    "id": "ep-1",
    "provider_id": "deepseek",
    "model_name": "deepseek-v4",
    "native_format": "anthropic_messages",
    "upstream_model": "deepseek-v4",
    "base_url": "https://api.deepseek.com/anthropic",
    "model_kind": "chat",
    "priority": "100",
    "enabled": "true",
}

CAPABILITY_KEYS = ("input_modalities", "effort_levels", "effort_default")

REGISTRY_DDL = """
CREATE TABLE endpoints (
    id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL,
    native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL,
    model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL,
    model_version TEXT, context_window INTEGER, max_output_tokens INTEGER,
    input_modalities TEXT, effort_levels TEXT, effort_default TEXT
);
"""

LEGACY_ENDPOINTS_DDL = """
CREATE TABLE endpoints (
    id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL,
    native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL,
    model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL,
    model_version TEXT, context_window INTEGER, max_output_tokens INTEGER
);
"""


def _init_registry(path: Path, endpoints_ddl: str = REGISTRY_DDL) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT);"
        + endpoints_ddl
    )
    conn.execute(
        "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek')"
    )
    conn.commit()
    conn.close()


def _init_kv_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT, cost_center TEXT, tenant_id TEXT);
        CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
        CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT, expires_at TEXT, key_alias TEXT);
        """
    )
    conn.commit()
    conn.close()


def _error_fields(body: dict) -> set[str]:
    return {str(item.get("field")) for item in body.get("errors") or []}


def _error_messages(body: dict, field: str) -> str:
    return "；".join(
        str(item.get("message") or "")
        for item in body.get("errors") or []
        if item.get("field") == field
    )


class EndpointCapabilityBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.admin = root / "admin.db"
        self.usage = root / "usage.db"
        _init_registry(self.registry)
        _init_kv_db(self.keys)

        self.role = "platform_admin"
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-1",
        }
        self.plans: dict = {}
        self.run_admin = mock.AsyncMock(
            return_value=(
                0,
                {
                    "ok": True,
                    "changes": [{"op": "endpoint.upsert", "diff": {"input_modalities": [None, ["text", "image"]]}}],
                    "reload_required": False,
                },
                None,
                None,
            )
        )
        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
        self.record_reload = mock.AsyncMock()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", self.run_admin),
            mock.patch.object(main, "_gateway_reload", self.gateway_reload),
            mock.patch.object(main, "_record_reload", self.record_reload),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(
                main,
                "_estimate_impact",
                mock.Mock(return_value={"available": True, "model_groups": [], "organizations": []}),
            ),
            mock.patch.object(
                main.catalog_governance_module, "validate_v12_ops", mock.Mock(return_value=None)
            ),
        ]
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def validate(self, overrides: dict | None = None) -> httpx.Response:
        values = {**VALID_ENDPOINT, **(overrides or {})}
        return await self.client.post(
            "/api/forms/validate", json={"kind": "endpoint_upsert", "values": values}
        )

    async def plan(self, ops: list, form: dict | None = None) -> httpx.Response:
        body: dict = {"ops": ops, "reason": "能力登记"}
        if form is not None:
            body["form"] = form
        return await self.client.post("/api/change/plan", json=body)

    def endpoint_op(self, **overrides) -> dict:
        return {"op": "endpoint.upsert", **VALID_ENDPOINT, **overrides}

    def assert_form_validation_error(self, response: httpx.Response, expected_field: str) -> dict:
        self.assertEqual(response.status_code, 422, response.text)
        body = response.json()
        self.assertEqual(body.get("error"), "form_validation_failed", body)
        self.assertTrue(str(body.get("detail") or "").strip(), body)
        errors = body.get("errors")
        self.assertIsInstance(errors, list)
        self.assertTrue(errors, body)
        for item in errors:
            for key in ("field", "label", "message"):
                self.assertIn(key, item, item)
                self.assertTrue(str(item[key]).strip(), item)
        self.assertIn(expected_field, _error_fields(body), body)
        return body

    def db_snapshot(self) -> dict:
        conn = sqlite3.connect(self.registry)
        try:
            return {
                "providers": conn.execute("SELECT * FROM providers ORDER BY id").fetchall(),
                "endpoints": conn.execute("SELECT * FROM endpoints ORDER BY id").fetchall(),
            }
        finally:
            conn.close()


class EndpointCapabilityValidationTests(EndpointCapabilityBase):
    async def test_ac1_endpoint_form_validate_accepts_capability_values_in_text_and_native_shapes(self):
        valid_cases = [
            {"input_modalities": "text, image", "effort_levels": "low, high", "effort_default": "high"},
            {"input_modalities": ["text", "image"], "effort_levels": ["low", "high"], "effort_default": "high"},
            {"input_modalities": "text,image,audio,video,file", "effort_levels": "low", "effort_default": "low"},
            {"input_modalities": "text", "effort_levels": ""},
            {"input_modalities": "", "effort_levels": "", "effort_default": ""},
            {"input_modalities": [], "effort_levels": [], "effort_default": ""},
        ]
        before = self.db_snapshot()
        for overrides in valid_cases:
            with self.subTest(overrides=overrides):
                response = await self.validate(overrides)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIs(response.json().get("ok"), True)
        self.assertEqual(self.db_snapshot(), before)
        self.assertEqual(self.plans, {})
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()

    async def test_ac1_endpoint_form_validate_rejects_invalid_capabilities_with_field_errors(self):
        many_levels = ",".join(f"l{i}" for i in range(17))
        cases = [
            ({"input_modalities": "bogus"}, "input_modalities", "只能是"),
            ({"input_modalities": "image"}, "input_modalities", "必须包含 text"),
            ({"input_modalities": "text,hologram"}, "input_modalities", "只能是"),
            ({"effort_levels": "low, high, low"}, "effort_levels", "重复"),
            ({"effort_levels": "low,high,low"}, "effort_levels", "low"),
            ({"effort_levels": "High"}, "effort_levels", "不合法"),
            ({"effort_levels": "1low"}, "effort_levels", "不合法"),
            ({"effort_levels": "a" * 33}, "effort_levels", "不合法"),
            ({"effort_levels": many_levels}, "effort_levels", "最多 16 个"),
            ({"effort_levels": "low, high", "effort_default": "High"}, "effort_default", "非法"),
            ({"effort_levels": "low, high", "effort_default": "max"}, "effort_default", "必须是思考档位里的一个"),
            ({"effort_levels": "", "effort_default": "high"}, "effort_default", "就要同时填思考档位"),
            ({"effort_default": "high"}, "effort_default", "就要同时填思考档位"),
        ]
        before = self.db_snapshot()
        for overrides, field, fragment in cases:
            with self.subTest(overrides=overrides):
                response = await self.validate(overrides)
                body = self.assert_form_validation_error(response, field)
                message = _error_messages(body, field)
                self.assertIn(fragment, message, body)
        self.assertEqual(self.db_snapshot(), before)
        self.assertEqual(self.plans, {})
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()

    async def test_ac1_endpoint_form_validate_requires_positive_integers(self):
        cases = [
            ({"context_window": "abc"}, "context_window", "上下文窗口 要是正整数"),
            ({"context_window": "0"}, "context_window", "上下文窗口 要是正整数"),
            ({"context_window": "-5"}, "context_window", "上下文窗口 要是正整数"),
            ({"context_window": "1.5"}, "context_window", "上下文窗口 要是正整数"),
            ({"max_output_tokens": "abc"}, "max_output_tokens", "输出上限 要是正整数"),
            ({"max_output_tokens": "0"}, "max_output_tokens", "输出上限 要是正整数"),
            ({"max_output_tokens": "-3"}, "max_output_tokens", "输出上限 要是正整数"),
        ]
        for overrides, field, message_text in cases:
            with self.subTest(overrides=overrides):
                response = await self.validate(overrides)
                body = self.assert_form_validation_error(response, field)
                self.assertIn(message_text, _error_messages(body, field), body)
        for overrides in ({"context_window": "1"}, {"max_output_tokens": "1"}, {"context_window": "128000", "max_output_tokens": "8192"}):
            with self.subTest(valid=overrides):
                response = await self.validate(overrides)
                self.assertEqual(response.status_code, 200, response.text)

    async def test_ac1_change_plan_shares_validation_and_does_not_silently_dedupe(self):
        valid_op = self.endpoint_op(
            input_modalities=["text", "image"],
            effort_levels=["low", "high"],
            effort_default="high",
        )
        before = self.db_snapshot()
        ok = await self.plan([valid_op])
        self.assertEqual(ok.status_code, 200, ok.text)
        ok_body = ok.json()
        self.assertTrue(ok_body.get("change_token"), ok_body)
        self.run_admin.assert_awaited_once()
        doc = self.run_admin.call_args.args[0]
        self.assertEqual(self.run_admin.call_args.kwargs.get("plan_only"), True)
        self.assertEqual(doc["ops"], [valid_op], "计划原样带能力字段，不改写不重排")
        self.assertEqual(self.db_snapshot(), before, "预览不写库")
        self.plans.clear()
        self.run_admin.reset_mock()

        invalid_cases = [
            (self.endpoint_op(effort_levels=["low", "low"]), "effort_levels"),
            (self.endpoint_op(input_modalities=["image"]), "input_modalities"),
            (self.endpoint_op(effort_levels=["low", "high"], effort_default="max"), "effort_default"),
        ]
        for op, field in invalid_cases:
            with self.subTest(op=op):
                rejected = await self.plan([op])
                self.assert_form_validation_error(rejected, field)
                self.assertEqual(self.plans, {}, "被拒的计划不得签发可应用令牌")
                self.run_admin.assert_not_awaited()

        # 带 form 声明时与 validate 接口给同一字段结果
        form_rejected = await self.plan(
            [self.endpoint_op(effort_levels=["low", "low"])],
            form={"kind": "endpoint_upsert", "values": {**VALID_ENDPOINT, "effort_levels": "low, low"}},
        )
        self.assert_form_validation_error(form_rejected, "effort_levels")
        self.assertEqual(self.plans, {})

    async def test_ac2_clearing_capability_fields_keeps_op_keys_absent_and_empty_levels_array(self):
        cleared_op = self.endpoint_op()
        before = self.db_snapshot()
        planned = await self.plan([cleared_op], form={"kind": "endpoint_upsert", "values": {**VALID_ENDPOINT, "input_modalities": "", "effort_levels": "", "effort_default": ""}})
        self.assertEqual(planned.status_code, 200, planned.text)
        token = planned.json()["change_token"]
        doc = self.run_admin.call_args.args[0]
        self.assertEqual(self.run_admin.call_args.kwargs.get("plan_only"), True)
        for key in CAPABILITY_KEYS:
            self.assertNotIn(key, doc["ops"][0], f"清空能力字段不得写 {key}，由整行替换清掉")
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        doc = self.run_admin.call_args.args[0]
        self.assertEqual(self.run_admin.call_args.kwargs.get("plan_only"), False)
        for key in CAPABILITY_KEYS:
            self.assertNotIn(key, doc["ops"][0])
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self.db_snapshot(), before)
        self.assertEqual(self.plans, {})

        # 页面「登记为不提供档位」提交空数组：原样保留，不被当成没登记（None）或丢掉
        no_levels_op = self.endpoint_op(input_modalities=["text"], effort_levels=[])
        self.run_admin.reset_mock()
        planned = await self.plan(
            [no_levels_op],
            form={"kind": "endpoint_upsert", "values": {**VALID_ENDPOINT, "input_modalities": "text", "effort_levels": [], "effort_default": ""}},
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        doc = self.run_admin.call_args.args[0]
        self.assertEqual(doc["ops"][0]["input_modalities"], ["text"])
        self.assertEqual(doc["ops"][0]["effort_levels"], [], "空档位数组是登记过不提供档位，不得丢掉")
        self.assertNotIn("effort_default", doc["ops"][0])

    async def test_ac2_no_config_write_permission_rejected_with_zero_change(self):
        self.role = "cost_admin"
        before = self.db_snapshot()
        for path, payload in (
            (
                "/api/forms/validate",
                {"kind": "endpoint_upsert", "values": {**VALID_ENDPOINT, "input_modalities": "text,image"}},
            ),
            (
                "/api/change/plan",
                {
                    "ops": [self.endpoint_op(input_modalities=["text", "image"], effort_levels=["low"], effort_default="low")],
                    "reason": "无权限",
                },
            ),
        ):
            with self.subTest(path=path):
                response = await self.client.post(path, json=payload)
                self.assertEqual(response.status_code, 403, response.text)
                body = response.json()
                self.assertEqual(body.get("error"), "forbidden", body)
                self.assertEqual(body.get("action"), "config.write", body)
        self.assertEqual(self.plans, {})
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()
        self.assertEqual(self.db_snapshot(), before)


class EndpointCapabilityReadTests(EndpointCapabilityBase):
    async def test_ac1_endpoints_list_returns_capability_three_states_in_order(self):
        conn = sqlite3.connect(self.registry)
        conn.executemany(
            "INSERT INTO endpoints(id, provider_id, model_name, native_format, upstream_model, base_url, "
            "model_kind, priority, enabled, input_modalities, effort_levels, effort_default) "
            "VALUES (?, 'deepseek', 'deepseek-v4', 'anthropic_messages', 'deepseek-v4', "
            "'https://api.deepseek.com/anthropic', 'chat', 100, 1, ?, ?, ?)",
            [
                ("e-full", '["text", "image"]', '["low", "high"]', "high"),
                ("e-cleared", None, None, None),
                ("e-no-levels", '["text"]', "[]", None),
                ("e-empty-modalities", "[]", None, None),
            ],
        )
        conn.commit()
        conn.close()
        response = await self.client.get("/api/endpoints")
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row["id"]: row for row in response.json()["endpoints"]}
        self.assertEqual(rows["e-full"]["input_modalities"], ["text", "image"])
        self.assertEqual(rows["e-full"]["effort_levels"], ["low", "high"])
        self.assertEqual(rows["e-full"]["effort_default"], "high")
        self.assertIsNone(rows["e-cleared"]["input_modalities"])
        self.assertIsNone(rows["e-cleared"]["effort_levels"])
        self.assertIsNone(rows["e-cleared"]["effort_default"])
        self.assertEqual(rows["e-no-levels"]["input_modalities"], ["text"])
        self.assertEqual(rows["e-no-levels"]["effort_levels"], [], "空数组不得被并成未登记 None")
        self.assertIsNone(rows["e-no-levels"]["effort_default"])
        self.assertEqual(rows["e-empty-modalities"]["input_modalities"], [])
        self.assertIsNone(rows["e-empty-modalities"]["effort_levels"])

    async def test_ac2_endpoints_list_omits_capability_keys_when_registry_lacks_columns(self):
        legacy = Path(self.tmp.name) / "legacy.db"
        _init_registry(legacy, LEGACY_ENDPOINTS_DDL)
        conn = sqlite3.connect(legacy)
        conn.execute(
            "INSERT INTO endpoints VALUES ('e-old','deepseek','deepseek-v4','anthropic_messages',"
            "'deepseek-v4','https://api.deepseek.com/anthropic','chat',100,1,NULL,NULL,NULL)"
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "REGISTRY_DB", str(legacy)):
            response = await self.client.get("/api/endpoints")
        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()["endpoints"][0]
        for key in CAPABILITY_KEYS:
            self.assertNotIn(key, row, f"老库缺列时不带 {key} 键")


class CapabilityColumnsNotInRoutingTests(unittest.TestCase):
    def test_ac2_capability_columns_not_read_by_routing_conversion_or_billing(self):
        repo_root = Path(__file__).resolve().parents[3]
        columns = ("input_modalities", "effort_levels", "effort_default")

        gateway_src = repo_root / "gateway" / "src"
        allowed_rust = []
        offending_rust = []
        for path in sorted(gateway_src.rglob("*.rs")):
            rel = path.relative_to(gateway_src).as_posix()
            text = path.read_text(encoding="utf-8")
            hits = [name for name in columns if name in text]
            if not hits:
                continue
            if rel.startswith("admin_apply/") or rel.startswith("migrate/") or rel == "presets.rs":
                allowed_rust.append(rel)
            else:
                offending_rust.append((rel, hits))
        self.assertEqual(
            offending_rust,
            [],
            "选路/协议转换/计费路径不得读取能力登记三列（只允许管理面写入、迁移与模板）",
        )
        self.assertIn("admin_apply/validate.rs", allowed_rust)
        self.assertIn("migrate/spec.rs", allowed_rust)

        admin_root = repo_root / "aigateway-admin"
        for subdir in ("server/usage", "server/pricing"):
            for path in sorted((admin_root / subdir).rglob("*.py")):
                text = path.read_text(encoding="utf-8")
                hits = [name for name in columns if name in text]
                self.assertEqual(hits, [], f"计费/用量路径不得读取能力登记列：{path}")

        validation_src = (admin_root / "server" / "chat" / "validation.py").read_text(encoding="utf-8")
        for name in columns:
            self.assertIn(name, validation_src, "服务端校验源应覆盖三列")
        registry_src = (gateway_src / "registry.rs").read_text(encoding="utf-8")
        for name in columns:
            self.assertNotIn(name, registry_src, f"选路加载不得读取 {name}")


if __name__ == "__main__":
    unittest.main()
