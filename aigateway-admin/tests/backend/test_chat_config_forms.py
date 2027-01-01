"""议题 #120：配置类请求先出可填写表单（AC-1）与模型未出表单时页面兜底（AC-2）。

本文件只放测试与假上游/临时库夹具，不改实现。覆盖：
- AC-1 系统提示词要求配置类请求先调 propose_* 出可填写表单并以首条 system 消息发送；
  工具声明允许未指定接入方编号出空表单；表单字段必填/枚举/格式提示、空编号新建空表单、
  已有接入方/接入点整行预填（含停用状态）且 propose 只出规格不写库；a2ui 转可填写 Form；
  对话表单与页面表单产出同一份 provider.upsert / endpoint.upsert 变更文档，经共用
  /api/change/plan 预览与 /api/change/apply 确认后才应用。
- AC-2 模型只回文字或不可用时不出表单、不产生任何变更且零落库；对话与页面两条线共用
  config.write 权限、变更计划/应用入口与落库审计文档。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import write as chat_write

TEST_KEY = "sk-chat-120-test-secret-0123456789abcdef"


def _sse_events(response: httpx.Response) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for frame in response.text.split("\n\n"):
        frame = frame.strip()
        if not frame:
            continue
        name = ""
        data: dict = {}
        for line in frame.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if name:
            events.append((name, data))
    return events


def _text_of(events: list[tuple[str, dict]]) -> str:
    return "".join(str(data.get("text") or "") for name, data in events if name == "text.delta")


def _a2ui_forms(events: list[tuple[str, dict]]) -> list[dict]:
    forms: list[dict] = []
    for name, data in events:
        if name != "a2ui":
            continue
        for key in ("createSurface", "updateComponents"):
            payload = data.get(key) if isinstance(data, dict) else None
            if not isinstance(payload, dict):
                continue
            for component in payload.get("components") or []:
                if isinstance(component, dict) and component.get("component") == "Form":
                    forms.append(component)
    return forms


def _tool_reply(name: str, arguments: dict | None = None) -> httpx.Response:
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments or {}, ensure_ascii=False)},
            }
        ],
    }
    return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "tool_calls"}]})


def _text_reply(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]},
    )


class FakeUpstream:
    """记录收到的请求体，按剧本返回工具调用、纯文本或错误。"""

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        self.requests.append(body)
        return self.responder(len(self.requests) - 1, body, request)


class ChatConfigFormBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        AuthStore(self.admin).initialize()

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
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
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER, status TEXT);
            CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER, PRIMARY KEY (user_id, organization_id));
            CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER);
            CREATE TABLE organization_members (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER, PRIMARY KEY (team_id, user_id));
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER DEFAULT 0, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, key_prefix TEXT, expires_at TEXT);
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');
            INSERT INTO users VALUES ('sub-1','t1','internal','alice','alice','alice',1,'active');
            INSERT INTO organization_memberships VALUES ('sub-1','org-a','org_member',1);
            INSERT INTO dictionary_entries VALUES ('application','app1','t1','应用一',1);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('k1','t1','h1',1,'sub-1','org-a');
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER,
                calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER,
                cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT
            );
            INSERT INTO usage_meta VALUES ('day_offset_minutes','0');
            """
        )
        conn.commit()
        conn.close()

        self.ctx = {"account_id": "acc-120", "login_name": "root", "display_name": "Root", "kind": "internal", "session_id": "s1"}
        self.role = "platform_admin"
        self.admin_calls: list[dict] = []

        async def fake_run_admin(doc, plan_only):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
            if plan_only:
                op = (doc.get("ops") or [{}])[0]
                return (0, {"ok": True, "changes": [{"op": op.get("op"), "id": op.get("id")}], "reload_required": True}, None, None)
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
            mock.patch.object(main, "_gateway_reload", new=mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
            mock.patch.dict(
                os.environ,
                {
                    "CHAT_LLM_API_KEY": TEST_KEY,
                    "DEEPSEEK_API_KEY": "",
                    "CHAT_LLM_BASE_URL": "http://127.0.0.1:19999",
                    "CHAT_LLM_MODEL": "deepseek-flash",
                    "CHAT_LLM_STREAM": "0",
                },
                clear=False,
            ),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        self.tmp.cleanup()

    @contextlib.contextmanager
    def _upstream(self, responder):
        fake = FakeUpstream(responder)
        original = httpx.AsyncClient

        def factory(*args, **kwargs):
            kwargs.pop("transport", None)
            return original(*args, transport=httpx.MockTransport(fake), **kwargs)

        with mock.patch.object(chat_routes.httpx, "AsyncClient", side_effect=factory):
            yield fake

    async def _post(self, message: str, responder):
        with self._upstream(responder) as fake:
            response = await self.client.post("/api/chat", json={"message": message})
        return response, fake

    def _snapshot(self) -> dict:
        out: dict = {}
        for table in ("providers", "endpoints", "settings", "admin_changes"):
            conn = sqlite3.connect(self.registry)
            try:
                out[table] = conn.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
            finally:
                conn.close()
        return out


class ChatConfigFormTests(ChatConfigFormBase):
    # ─── AC-1 对话先出可填写表单 ──────────────────────────────────────────

    async def test_system_prompt_requires_fillable_form_first(self):
        prompt = chat_routes.SYSTEM_PROMPT
        for phrase in ("propose_*", "先调用", "可填写表单", "不要用文字逐项追问", "接入方", "接入点"):
            self.assertIn(phrase, prompt)
        schemas = {item["function"]["name"]: item["function"] for item in chat_routes._tool_schemas("platform_admin")}
        self.assertIn("propose_provider_upsert", schemas)
        self.assertIn("propose_endpoint_upsert", schemas)
        provider_schema = schemas["propose_provider_upsert"]
        self.assertEqual(provider_schema["parameters"]["required"], [])
        self.assertIn("空表单", provider_schema["parameters"]["properties"]["id"]["description"])
        endpoint_schema = schemas["propose_endpoint_upsert"]
        self.assertEqual(endpoint_schema["parameters"]["required"], ["id"])

    async def test_chat_request_sends_system_prompt_and_returns_blank_provider_form(self):
        before = self._snapshot()

        def responder(index, body, request):
            if index == 0:
                return _tool_reply("propose_provider_upsert", {})
            return _text_reply("请填写上面的接入方表单。")

        response, fake = await self._post("帮我新建接入方", responder)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(fake.requests), 2)
        first = fake.requests[0]
        self.assertEqual(first["messages"][0], {"role": "system", "content": chat_routes.SYSTEM_PROMPT})
        self.assertEqual(first["messages"][1], {"role": "user", "content": "帮我新建接入方"})
        tool_names = [item["function"]["name"] for item in first.get("tools") or []]
        self.assertIn("propose_provider_upsert", tool_names)
        self.assertIn("propose_endpoint_upsert", tool_names)

        events = _sse_events(response)
        tools = [data for name, data in events if name == "tool.call"]
        self.assertEqual([item["name"] for item in tools], ["propose_provider_upsert"])
        forms = _a2ui_forms(events)
        self.assertEqual(len(forms), 1)
        form = forms[0]
        self.assertEqual(form["component"], "Form")
        self.assertEqual(form["title"], "新建 / 修改接入方")
        self.assertEqual(form["action"], "plan_provider_upsert")
        self.assertEqual(form["submitLabel"], "出变更计划")
        fields = {field["name"]: field for field in form["fields"]}
        self.assertEqual(fields["id"]["value"], "")
        self.assertTrue(fields["id"]["required"])
        self.assertEqual(fields["id"]["placeholder"], "deepseek")
        self.assertTrue(fields["name"]["required"])
        self.assertEqual(fields["enabled"]["type"], "checkbox")
        self.assertEqual(fields["enabled"]["value"], "true")
        self.assertNotIn("credential_ref", fields)
        self.assertEqual(self._snapshot(), before)

    async def test_chat_endpoint_edit_request_prefills_disabled_state_into_form(self):
        before = self._snapshot()

        def responder(index, body, request):
            if index == 0:
                return _tool_reply("propose_endpoint_upsert", {"id": "e-off"})
            return _text_reply("请检查表单后提交。")

        response, _fake = await self._post("把 e-off 这个接入点改一下", responder)
        self.assertEqual(response.status_code, 200, response.text)
        forms = _a2ui_forms(_sse_events(response))
        self.assertEqual(len(forms), 1)
        form = forms[0]
        self.assertEqual(form["action"], "plan_endpoint_upsert")
        fields = {field["name"]: field for field in form["fields"]}
        self.assertEqual(fields["id"]["value"], "e-off")
        self.assertEqual(fields["provider_id"]["value"], "deepseek")
        self.assertEqual(fields["model_name"]["value"], "deepseek-v4")
        self.assertEqual(fields["native_format"]["value"], "anthropic_messages")
        self.assertEqual(fields["native_format"]["type"], "select")
        self.assertEqual(
            [option["value"] for option in fields["native_format"]["options"]],
            ["anthropic_messages", "openai_chat", "openai_responses"],
        )
        self.assertEqual(fields["upstream_model"]["value"], "deepseek-v4")
        self.assertEqual(fields["base_url"]["value"], "https://api.deepseek.com/anthropic")
        self.assertEqual(fields["priority"]["value"], "10")
        # 已有对象整行预填，含停用现状（0 → 复选框 false）
        self.assertEqual(fields["enabled"]["type"], "checkbox")
        self.assertEqual(fields["enabled"]["value"], "false")
        self.assertEqual(fields["model_version"]["value"], "2026-12-01")
        self.assertEqual(fields["context_window"]["value"], "64000")
        self.assertEqual(fields["max_output_tokens"]["value"], "8192")
        self.assertEqual(fields["input_modalities"]["value"], "text, image")
        self.assertEqual(fields["effort_levels"]["value"], "low, high")
        self.assertEqual(fields["effort_default"]["value"], "high")
        self.assertEqual(self._snapshot(), before)

    async def test_propose_provider_upsert_empty_id_returns_blank_form_without_writing(self):
        before = self._snapshot()
        proposed = chat_write.propose("provider_upsert", {})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["kind"], "provider_upsert")
        self.assertEqual(proposed["op"], "provider.upsert")
        form = proposed["form"]
        self.assertEqual(form["title"], "新建 / 修改接入方")
        self.assertEqual(form["action"], "plan_provider_upsert")
        fields = {field["name"]: field for field in form["fields"]}
        self.assertEqual(fields["id"]["value"], "")
        self.assertEqual(fields["id"]["required"], True)
        self.assertIn("deepseek", fields["id"]["placeholder"])
        self.assertIn("六位十六进制", fields["logo_color"]["label"])
        self.assertIn("小写字母、数字", fields["type"]["help"])
        self.assertNotIn("credential_ref", fields)
        self.assertEqual(proposed["defaults"], {})

        named = chat_routes.run_tool("propose_provider_upsert", {"id": "verify-120", "name": "测试接入方"}, role="platform_admin")
        self.assertTrue(named["ok"], named)
        named_fields = {field["name"]: field for field in named["form"]["fields"]}
        self.assertEqual(named_fields["id"]["value"], "verify-120")
        self.assertEqual(named_fields["name"]["value"], "测试接入方")
        self.assertEqual(named["defaults"].get("credential_ref"), "VERIFY_120_API_KEY")
        self.assertEqual(self._snapshot(), before)

    async def test_propose_endpoint_upsert_prefills_existing_disabled_row_and_validation_hints(self):
        before = self._snapshot()
        proposed = chat_write.propose("endpoint_upsert", {"id": "e-off"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "endpoint.upsert")
        form = proposed["form"]
        self.assertEqual(form["action"], "plan_endpoint_upsert")
        fields = {field["name"]: field for field in form["fields"]}
        for name in ("id", "provider_id", "model_name", "native_format", "upstream_model", "base_url", "model_kind", "priority"):
            self.assertTrue(fields[name]["required"], name)
        self.assertEqual(fields["enabled"]["value"], "false")
        self.assertEqual(fields["priority"]["value"], "10")
        self.assertEqual(fields["input_modalities"]["value"], "text, image")
        self.assertEqual(fields["effort_levels"]["value"], "low, high")
        self.assertEqual(fields["effort_default"]["value"], "high")

        blank_errors = chat_write.validate_values("endpoint_upsert", {})
        for message in (
            "接入点编号 必填",
            "接入方编号 必填",
            "客户端模型名 必填",
            "协议面 必填",
            "上游模型名 必填",
            "基础地址 必填",
            "模型类型（只支持 chat） 必填",
            "优先级（越大越先试） 必填",
        ):
            self.assertIn(message, blank_errors)
        valid = {
            "id": "verify-120-ep",
            "provider_id": "kimi",
            "model_name": "verify-120-model",
            "native_format": "openai_chat",
            "upstream_model": "verify-120-model",
            "base_url": "https://example.test/v1",
            "model_kind": "chat",
            "priority": "100",
        }
        self.assertEqual(chat_write.validate_values("endpoint_upsert", valid), [])
        self.assertEqual(fields["native_format"]["type"], "select")
        self.assertEqual(
            [option["value"] for option in fields["native_format"]["options"]],
            ["anthropic_messages", "openai_chat", "openai_responses"],
        )
        self.assertEqual(fields["input_modalities"]["type"], "multiselect")
        self.assertEqual(
            [option["value"] for option in fields["input_modalities"]["options"]],
            ["text", "image", "audio", "video", "file"],
        )
        self.assertTrue(
            any("优先级 要是整数" in item
                for item in chat_write.validate_values("endpoint_upsert", {**valid, "priority": "abc"}))
        )
        self.assertTrue(
            any("优先级 要在 0 到 10000 之间" in item
                for item in chat_write.validate_values("endpoint_upsert", {**valid, "priority": "-1"}))
        )
        provider_blank = chat_write.validate_values("provider_upsert", {})
        self.assertIn("接入方编号 必填", provider_blank)
        self.assertIn("名称 必填", provider_blank)
        self.assertEqual(self._snapshot(), before)

    async def test_a2ui_renders_fillable_form_component_from_propose_result(self):
        provider = chat_write.propose("provider_upsert", {"id": "verify-120", "name": "测试接入方"})
        self.assertTrue(provider["ok"], provider)
        blocks, diagnostics = chat_a2ui.blocks_for_tool("propose_provider_upsert", provider, "t0")
        self.assertEqual(diagnostics, [])
        self.assertEqual(len(blocks), 1)
        form = blocks[0]
        self.assertEqual(form["component"], "Form")
        self.assertEqual(form["action"], "plan_provider_upsert")
        self.assertIn("新建 / 修改接入方", form["title"])
        self.assertEqual(form["defaults"], {"credential_ref": "VERIFY_120_API_KEY"})
        names = [field["name"] for field in form["fields"]]
        self.assertIn("logo_color", names)
        self.assertIn("type", names)
        self.assertIn("website", names)

        endpoint = chat_write.propose("endpoint_upsert", {"id": "e-off"})
        blocks2, diagnostics2 = chat_a2ui.blocks_for_tool("propose_endpoint_upsert", endpoint, "t1")
        self.assertEqual(diagnostics2, [])
        self.assertEqual(len(blocks2), 1)
        form2 = blocks2[0]
        self.assertEqual(form2["component"], "Form")
        self.assertEqual(form2["action"], "plan_endpoint_upsert")
        fields2 = {field["name"]: field for field in form2["fields"]}
        self.assertEqual(fields2["enabled"]["value"], "false")
        self.assertEqual(fields2["native_format"]["type"], "select")

    # ─── AC-2 模型漏出表单零变更、页面路径与共用链路 ─────────────────────

    async def test_plain_text_or_upstream_error_returns_no_form_and_zero_changes(self):
        before = self._snapshot()
        response, _fake = await self._post(
            "帮我新建接入方",
            lambda index, body, request: _text_reply("请问接入方编号是什么？"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        events = _sse_events(response)
        self.assertEqual(_a2ui_forms(events), [])
        self.assertNotIn("tool.call", [name for name, _ in events])
        self.assertIn("请问接入方编号是什么？", _text_of(events))
        self.assertEqual(self._snapshot(), before)

        response2, _fake2 = await self._post(
            "帮我修改接入点",
            lambda index, body, request: httpx.Response(500, content=b"upstream boom"),
        )
        self.assertEqual(response2.status_code, 200, response2.text)
        events2 = _sse_events(response2)
        self.assertEqual(_a2ui_forms(events2), [])
        self.assertEqual([name for name, _ in events2 if name in ("error", "done")], ["error", "done"])
        self.assertEqual(self._snapshot(), before)

        with mock.patch.dict(os.environ, {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""}, clear=False):
            response3, fake3 = await self._post(
                "帮我新建接入方",
                lambda index, body, request: _text_reply("不应调用模型"),
            )
        self.assertEqual(fake3.requests, [])
        events3 = _sse_events(response3)
        self.assertEqual(_a2ui_forms(events3), [])
        self.assertEqual(self._snapshot(), before)

    async def test_propose_tools_require_config_write_permission(self):
        for op, kind in (("provider.upsert", "provider_upsert"), ("endpoint.upsert", "endpoint_upsert")):
            self.assertEqual(perm.action_for_op(op), "config.write")
            self.assertEqual(perm.tool_action("propose_" + kind), "config.write")
        for role, expected in (
            ("platform_admin", True),
            ("ops", True),
            ("cost_admin", False),
            ("internal_readonly", False),
            ("internal_member", False),
        ):
            self.assertEqual(perm.evaluate(role, "config.write").allowed, expected, role)
            self.assertEqual(chat_routes._tool_allowed(role, "propose_provider_upsert", {}), expected, role)
            self.assertEqual(chat_routes._tool_allowed(role, "propose_endpoint_upsert", {}), expected, role)
        readonly_tools = [item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")]
        self.assertFalse(any(name.startswith("propose_") for name in readonly_tools))
        denied = chat_routes.run_tool("propose_provider_upsert", {}, role="cost_admin")
        self.assertFalse(denied["ok"])
        self.assertIn("权限", denied["error"])

    async def test_chat_and_page_form_documents_share_preview_apply_and_audit(self):
        before = self._snapshot()
        provider_ops = [
            {
                "op": "provider.upsert",
                "id": "deepseek",
                "name": "DeepSeek",
                "credential_ref": "DEEPSEEK_API_KEY",
                "enabled": False,
                "logo": "logo.svg",
                "logo_color": "#4d6bfe",
                "type": "deepseek",
                "website": "https://www.deepseek.com",
                "api_key_url": "https://platform.deepseek.com/api_keys",
                "sort_order": 5,
            }
        ]
        endpoint_ops = [
            {
                "op": "endpoint.upsert",
                "id": "e-off",
                "provider_id": "deepseek",
                "model_name": "deepseek-v4",
                "native_format": "anthropic_messages",
                "upstream_model": "deepseek-v4",
                "base_url": "https://api.deepseek.com/anthropic",
                "model_kind": "chat",
                "priority": 10,
                "enabled": False,
                "model_version": "2026-12-01",
                "context_window": 64000,
                "max_output_tokens": 8192,
                "input_modalities": ["text", "image"],
                "effort_levels": ["low", "high"],
                "effort_default": "high",
            }
        ]

        # 无配置写权限的账号无论对话工具还是共用变更入口都被拒绝
        self.role = "cost_admin"
        denied = await self.client.post(
            "/api/change/plan",
            json={"ops": provider_ops, "reason": "对话表单：新建 / 修改接入方 deepseek"},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.role = "platform_admin"

        self.admin_calls.clear()
        previews = []
        for label, ops, reason in (
            ("对话路径", provider_ops, "对话表单：新建 / 修改接入方 deepseek"),
            ("页面路径", endpoint_ops, "编辑接入点 e-off"),
        ):
            response = await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertTrue(body["report"]["ok"])
            self.assertTrue(body["change_token"])
            previews.append((body["change_token"], ops, reason))
            self.assertEqual(self._snapshot(), before, label + " 预览不应写库")
        self.assertEqual([call["plan_only"] for call in self.admin_calls], [True, True])

        applied_docs = []
        for token, ops, reason in previews:
            applied = await self.client.post("/api/change/apply", json={"change_token": token})
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(applied.json()["exit_code"], 0)
            call = self.admin_calls[-1]
            self.assertFalse(call["plan_only"])
            self.assertEqual(call["doc"]["actor"], "acc-120")
            self.assertEqual(call["doc"]["reason"], reason)
            self.assertEqual(call["doc"]["ops"], ops)
            self.assertTrue(call["doc"].get("change_id"))
            applied_docs.append(call["doc"])
        self.assertEqual(applied_docs[0]["actor"], applied_docs[1]["actor"])
        self.assertEqual(self._snapshot(), before)


class KeyCreateDefaultAttributionFormContractTests(unittest.TestCase):
    """#98：key_create / key_rotate 默认归属字段帮助文案与属性描述契约（两线共用同一份规格）。"""

    def test_key_create_default_attribution_help_is_single_source_and_explicit(self):
        fields = {field["name"]: field for field in chat_write.form_fields("key_create")}
        expected_names = {
            "user_id", "team_id", "organization_id", "agent_id", "service_account",
            "id", "project_id", "application_id", "tool_id", "note", "expires_at",
        }
        self.assertTrue(expected_names.issubset(fields), f"key_create 字段名不得减少：{sorted(fields)}")
        self.assertEqual(chat_write.WRITE_KINDS["key_create"]["op"], "key.create")
        self.assertEqual(chat_write.form_spec("key_create", {})["action"], "plan_key_create")

        for name in ("project_id", "application_id", "tool_id"):
            help_text = str(fields[name].get("help") or "")
            self.assertTrue(help_text, f"{name} 必须带帮助文案")
            self.assertIn("不可原地修改", help_text, name)
            self.assertTrue(
                "轮换重签" in help_text or "重新签发" in help_text,
                f"{name} 帮助文案要写明更换归属需轮换重签：{help_text}",
            )
            self.assertNotIn("稍后可调整", help_text, name)

        project_help = str(fields["project_id"].get("help") or "")
        for phrase in ("团队成员", "团队服务账号", "projects", "不走归属字典"):
            self.assertIn(phrase, project_help, f"项目帮助文案缺少「{phrase}」：{project_help}")

        for name in ("application_id", "tool_id"):
            help_text = str(fields[name].get("help") or "")
            for phrase in ("存在", "同租户", "启用"):
                self.assertIn(phrase, help_text, f"{name} 帮助文案缺少「{phrase}」：{help_text}")

        properties = chat_write.WRITE_KINDS["key_create"]["properties"]
        for name in ("application_id", "tool_id"):
            description = str(properties[name].get("description") or "")
            for phrase in ("同租户", "启用"):
                self.assertIn(phrase, description, f"{name} 属性描述缺少「{phrase}」：{description}")

    def test_key_rotate_default_attribution_help_says_prefilled_and_editable(self):
        fields = {field["name"]: field for field in chat_write.form_fields("key_rotate")}
        for name in ("project_id", "application_id", "tool_id"):
            help_text = str(fields[name].get("help") or "")
            self.assertIn("预填自旧密钥", help_text, f"{name} 轮换帮助文案应说明预填自旧密钥：{help_text}")
            self.assertIn("可改", help_text, f"{name} 轮换帮助文案应说明可改新密钥默认归属：{help_text}")
            self.assertIn("默认归属", help_text, name)


if __name__ == "__main__":
    unittest.main()
