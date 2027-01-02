"""议题 #233：对话通道异常、轮次到顶、空正文与并发消息的明确收尾。

设计：docs/design/233-chat-error-closing.md。本文件只放测试与假上游传输（Mock），不含实现改动。
覆盖：
- AC-1 并发 409 / 超长与校验错误的中文 message、不调模型、结束后可继续；
- AC-2 上游未配置/401/403/429/5xx/其它状态/非 JSON/超时/不可达与内部异常在流式与非流式下的固定文案、
  单一 done、错误轮不进历史、日志脱敏与零泄露；
- AC-3 工具轮次上限、空正文只催一次与新的空正文收尾、DSML 正文标记（V4 / V4.1）代解析与
  不可解析时提醒一次后收尾、收尾提示随 answer 进入历史与日志以及流式与非流式一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.store import AuthStore
from server.chat import dsml
from server.chat import routes as chat_routes

TEST_KEY = "sk-chat-233-test-secret-0123456789abcdef"
RAW_UPSTREAM_SECRET = "upstream-raw-body-secret-233"
EMPTY_NOTE = "（模型没有返回内容，请换个说法再试）"
ROUND_LIMIT_NOTE = "（工具轮次已到上限，先给到这里）"
LEAK_NOTE = "\n\n（模型把工具调用写成了文本，没能执行；请换个说法再试）"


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


def _tool_calls(tool: str = "list_organizations", arguments: dict | None = None) -> list[dict]:
    return [{"id": "call_1", "name": tool, "arguments": json.dumps(arguments or {}, ensure_ascii=False)}]


def _json_reply(content: str | None = None, tool_calls: list[dict] | None = None) -> httpx.Response:
    message: dict = {"role": "assistant", "content": content or ""}
    if tool_calls:
        message["tool_calls"] = [
            {
                "id": item["id"],
                "type": "function",
                "function": {"name": item["name"], "arguments": item["arguments"]},
            }
            for item in tool_calls
        ]
    return httpx.Response(
        200,
        json={"choices": [{"message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}]},
    )


def _stream_reply(pieces: list[str] | None = None, tool_calls: list[dict] | None = None) -> httpx.Response:
    frames: list[str] = []
    for piece in pieces or []:
        frames.append("data: " + json.dumps({"choices": [{"delta": {"content": piece}}]}, ensure_ascii=False) + "\n\n")
    for index, item in enumerate(tool_calls or []):
        frames.append(
            "data: "
            + json.dumps(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": index,
                                        "id": item["id"],
                                        "type": "function",
                                        "function": {"name": item["name"], "arguments": item["arguments"]},
                                    }
                                ]
                            }
                        }
                    ]
                },
                ensure_ascii=False,
            )
            + "\n\n"
        )
    finish = "tool_calls" if tool_calls else "stop"
    frames.append("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": finish}]}, ensure_ascii=False) + "\n\n")
    frames.append("data: [DONE]\n\n")
    return httpx.Response(200, content="".join(frames).encode("utf-8"), headers={"content-type": "text/event-stream"})


def _reply(body: dict, content: str | None = None, pieces: list[str] | None = None, tool_calls: list[dict] | None = None) -> httpx.Response:
    if body.get("stream"):
        return _stream_reply(pieces=pieces if pieces is not None else ([content] if content else []), tool_calls=tool_calls)
    return _json_reply(content=content, tool_calls=tool_calls)


def _dsml_v4(invoke: str = "list_organizations", arguments: str = "{}") -> str:
    return (
        "我先查一下。\n\n"
        "<｜｜DSML｜｜ calls>\n"
        f'<｜｜DSML｜｜ invoke name="{invoke}">\n'
        f'<｜｜DSML｜｜ parameter name="arguments" string="true">{arguments}</｜｜DSML｜｜ parameter>\n'
        "</｜｜DSML｜｜ invoke>\n"
        "</｜｜DSML｜｜ calls>"
    )


def _dsml_v41(invoke: str = "list_organizations", arguments: str = "{}") -> str:
    return (
        "我先查一下。\n"
        '<｜DSML｜ calls>\n'
        f'<｜DSML｜ invoke name="{invoke}">\n'
        f'<｜DSML｜ parameter name="arguments" string="true">{arguments}</｜DSML｜ parameter>\n'
        "</｜DSML｜ invoke>\n"
        "</｜DSML｜ calls>"
    )


class FakeUpstream:
    """记录收到的请求体，按脚本返回 JSON/SSE 或抛传输异常。"""

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        index = len(self.requests)
        self.requests.append(body)
        result = self.responder(index, body, request)
        if asyncio.iscoroutine(result):
            result = await result
        return result


class ChatErrorClosingBase(unittest.IsolatedAsyncioTestCase):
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
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        # #544 C-6：对话 list_organizations 入口做完整身份模型就绪检查（7 表 + virtual_keys 归属列），
        # 原精简夹具缺 team_memberships/projects/agents 会让工具变 ok:false；补全为空表保留原有
        # 「工具轮次正常执行/异常收尾」验证语义。
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER, PRIMARY KEY (user_id, organization_id));"
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER, PRIMARY KEY (team_id, user_id));"
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER);"
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER, kill_switch INTEGER DEFAULT 0);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER DEFAULT 0, key_prefix TEXT, expires_at TEXT);"
            "INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');"
            "INSERT INTO users VALUES ('sub-1','t1','internal','alice','alice','alice',1,'active');"
            "INSERT INTO organization_memberships VALUES ('sub-1','org-a','org_member',1);"
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('k1','t1','h1',1,'sub-1','org-a');"
        )
        conn.commit()
        conn.close()
        sqlite3.connect(self.usage).close()
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root", "kind": "internal", "session_id": "s1"}
        self.role = "platform_admin"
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

    async def _post(
        self,
        message: str,
        *,
        conversation_id: str | None = None,
        stream: bool = False,
        responder=None,
        env: dict | None = None,
    ):
        payload: dict = {"message": message}
        if conversation_id:
            payload["conversation_id"] = conversation_id
        patch = {"CHAT_LLM_STREAM": "1" if stream else "0"}
        if env:
            patch.update(env)
        responder = responder or (lambda index, body, request: _reply(body, content="好的。"))
        with mock.patch.dict(os.environ, patch, clear=False), self._upstream(responder) as fake:
            response = await self.client.post("/api/chat", json=payload)
        return response, fake

    def _latest_log(self) -> dict:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT conversation_id, user_message, answer, diagnostics_json, status, error "
                "FROM chat_turn_logs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else {}
        finally:
            conn.close()

    def _all_logs_text(self) -> str:
        conn = sqlite3.connect(self.admin)
        try:
            rows = conn.execute(
                "SELECT COALESCE(user_message,'') || ' ' || COALESCE(answer,'') || ' ' || "
                "COALESCE(tool_calls_json,'') || ' ' || COALESCE(diagnostics_json,'') || ' ' || COALESCE(error,'') "
                "FROM chat_turn_logs"
            ).fetchall()
            return " || ".join(str(row[0]) for row in rows)
        finally:
            conn.close()


class ChatErrorClosingTests(ChatErrorClosingBase):
    # ─── AC-1 并发与校验错误 ─────────────────────────────────────────────────

    async def test_concurrent_second_message_is_rejected_without_model_call(self):
        # 历史守卫：同会话在途时 409 不调模型、不改历史，释放后可继续（文案字段由下一条用例证明）。
        chat_routes._conversations["conv-busy"] = {"messages": [], "updated_at": time.time(), "account_id": None}
        chat_routes._inflight.add("conv-busy")
        response, fake = await self._post("第二条", conversation_id="conv-busy")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json().get("error"), "conversation_busy")
        self.assertEqual(fake.requests, [])
        self.assertEqual(chat_routes._conversations["conv-busy"]["messages"], [])

        chat_routes._inflight.discard("conv-busy")
        after, after_fake = await self._post(
            "释放后再发", conversation_id="conv-busy", responder=lambda index, body, request: _reply(body, content="继续成功")
        )
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(len(after_fake.requests), 1)
        self.assertIn("继续成功", _text_of(_sse_events(after)))

    async def test_concurrent_second_message_returns_409_without_model_call_and_recovers(self):
        chat_routes._conversations["conv-busy"] = {"messages": [], "updated_at": time.time(), "account_id": None}
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[dict] = []

        async def responder(index, body, request):
            calls.append(body)
            if index == 0:
                started.set()
                await release.wait()
            return _reply(body, content="第一轮回答")

        with mock.patch.dict(os.environ, {"CHAT_LLM_STREAM": "0"}, clear=False), self._upstream(responder):
            first_task = asyncio.create_task(
                self.client.post("/api/chat", json={"message": "原请求", "conversation_id": "conv-busy"})
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            second = await self.client.post(
                "/api/chat", json={"message": "第二条", "conversation_id": "conv-busy"}
            )
            self.assertEqual(second.status_code, 409, second.text)
            body = second.json()
            self.assertEqual(body.get("error"), "conversation_busy")
            self.assertEqual(body.get("message"), "上一条消息还在处理中，请稍候再试")
            self.assertNotIn("conversation_busy", str(body.get("message") or ""))
            self.assertEqual(len(calls), 1, "并发第二条不应调用模型")
            release.set()
            first = await asyncio.wait_for(first_task, timeout=5)

        first_events = _sse_events(first)
        self.assertEqual([name for name, _ in first_events].count("done"), 1)
        history = chat_routes._conversations["conv-busy"]["messages"]
        self.assertEqual([item["role"] for item in history], ["user", "assistant"])
        self.assertEqual(history[0]["content"], "原请求")
        self.assertNotIn("第二条", " ".join(str(item.get("content")) for item in history))

        third, third_fake = await self._post(
            "恢复后的第三条", conversation_id="conv-busy", responder=lambda index, b, r: _reply(b, content="恢复成功")
        )
        self.assertEqual(third.status_code, 200, third.text)
        self.assertEqual(len(third_fake.requests), 1)
        third_events = _sse_events(third)
        self.assertIn("恢复成功", _text_of(third_events))

    async def test_validation_and_forbidden_errors_include_chinese_message(self):
        bad_json = await self.client.post("/api/chat", content="not json")
        self.assertEqual(bad_json.status_code, 422)
        self.assertEqual(bad_json.json().get("error"), "invalid_json")
        self.assertEqual(bad_json.json().get("message"), "请求格式不正确，请刷新页面后重试")

        empty = await self.client.post("/api/chat", json={"message": "   "})
        self.assertEqual(empty.status_code, 422)
        self.assertEqual(empty.json().get("error"), "empty_message")
        self.assertEqual(empty.json().get("message"), "请输入内容后再发送")

        too_long = await self.client.post("/api/chat", json={"message": "x" * 4001})
        self.assertEqual(too_long.status_code, 422)
        self.assertEqual(too_long.json().get("error"), "message_too_long")
        self.assertEqual(too_long.json().get("message"), "消息太长了（最多 4000 字），请缩短后再发送")

        # 4000 字边界保持可用，不把上限改小
        at_limit, fake = await self._post("x" * 4000, responder=lambda index, body, request: _reply(body, content="边界通过"))
        self.assertEqual(at_limit.status_code, 200, at_limit.text)
        self.assertEqual(len(fake.requests), 1)

        self.role = "machine"
        forbidden = await self.client.post("/api/chat", json={"message": "你好"})
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.json().get("error"), "forbidden")
        self.assertEqual(forbidden.json().get("message"), "当前账号没有该操作权限。")

    # ─── AC-2 上游异常文案与收尾 ─────────────────────────────────────────────

    def test_error_message_texts_match_design(self):
        cases = {
            401: ("model_unauthorized", "模型拒绝了访问（检查模型密钥配置），请稍后再试"),
            403: ("model_unauthorized", "模型拒绝了访问（检查模型密钥配置），请稍后再试"),
            429: ("model_rate_limited", "模型那边限流了，稍后再试"),
            500: ("model_failed", "模型服务出错了（HTTP 500），稍后再试"),
            502: ("model_failed", "模型服务出错了（HTTP 502），稍后再试"),
            418: ("model_failed", "模型请求未被接受（HTTP 418），请稍后再试"),
        }
        for status, expected in cases.items():
            self.assertEqual(chat_routes._error_message(status), expected, status)

    async def test_upstream_http_errors_map_to_chinese_text_and_single_done_in_both_modes(self):
        cases = [
            (401, "model_unauthorized", "模型拒绝了访问（检查模型密钥配置），请稍后再试"),
            (403, "model_unauthorized", "模型拒绝了访问（检查模型密钥配置），请稍后再试"),
            (429, "model_rate_limited", "模型那边限流了，稍后再试"),
            (500, "model_failed", "模型服务出错了（HTTP 500），稍后再试"),
            (418, "model_failed", "模型请求未被接受（HTTP 418），请稍后再试"),
        ]
        for stream in (False, True):
            for status, code, message in cases:
                with self.subTest(stream=stream, status=status):
                    response, _ = await self._post(
                        f"触发 {status}",
                        stream=stream,
                        responder=lambda index, body, request, status=status: httpx.Response(
                            status, content=("上游原始报错 " + RAW_UPSTREAM_SECRET).encode("utf-8")
                        ),
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    events = _sse_events(response)
                    errors = [data for name, data in events if name == "error"]
                    self.assertEqual(len(errors), 1, events)
                    self.assertEqual(errors[0].get("code"), code)
                    self.assertEqual(errors[0].get("message"), message)
                    self.assertEqual([name for name, _ in events].count("done"), 1)
                    self.assertEqual(events[-1][0], "done")
                    self.assertEqual(events[-2][0], "error")
                    self.assertNotIn(RAW_UPSTREAM_SECRET, response.text)
                    self.assertNotIn(TEST_KEY, response.text)
                    self.assertNotIn("HTTP 500 稍后", response.text)

    async def test_non_json_timeout_unreachable_and_unconfigured_map_to_chinese_text(self):
        cases = [
            ("non_json", "model_failed", "模型返回的内容无法解析，稍后再试", {"CHAT_LLM_API_KEY": TEST_KEY}),
            ("timeout", "model_timeout", "模型超时了（60 秒没回完），可以重发", {"CHAT_LLM_API_KEY": TEST_KEY}),
            ("unreachable", "model_unreachable", "模型不可达（检查模型地址配置与网络）", {"CHAT_LLM_API_KEY": TEST_KEY}),
            (
                "unconfigured",
                "model_not_configured",
                "对话通道未配置模型密钥（请管理员配置后重启）",
                {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""},
            ),
        ]
        for stream in (False, True):
            for case, code, message, env in cases:
                with self.subTest(stream=stream, case=case):
                    def responder(index, body, request, case=case):
                        if case == "non_json":
                            return httpx.Response(200, content=("<html>不是 JSON " + RAW_UPSTREAM_SECRET + "</html>").encode("utf-8"))
                        if case == "timeout":
                            raise httpx.ReadTimeout("读超时 " + RAW_UPSTREAM_SECRET, request=request)
                        if case == "unreachable":
                            raise httpx.ConnectError("连接失败 " + RAW_UPSTREAM_SECRET, request=request)
                        return _reply(body, content="不应调用模型")

                    response, fake = await self._post(f"触发 {case}", stream=stream, responder=responder, env=env)
                    self.assertEqual(response.status_code, 200, response.text)
                    events = _sse_events(response)
                    errors = [data for name, data in events if name == "error"]
                    self.assertEqual(len(errors), 1, events)
                    self.assertEqual(errors[0].get("code"), code)
                    self.assertEqual(errors[0].get("message"), message)
                    self.assertEqual([name for name, _ in events].count("done"), 1)
                    self.assertEqual(events[-1][0], "done")
                    self.assertEqual(events[-2][0], "error")
                    self.assertNotIn(RAW_UPSTREAM_SECRET, response.text)
                    self.assertNotIn(TEST_KEY, response.text)
                    if case == "unconfigured":
                        self.assertEqual(fake.requests, [])

    async def test_internal_error_hides_exception_details_and_logs_without_leak(self):
        async def fail_reply(*args, **kwargs):
            raise RuntimeError("内部炸了 " + TEST_KEY)
            yield  # pragma: no cover

        with mock.patch.object(chat_routes, "_reply", side_effect=fail_reply):
            response = await self.client.post("/api/chat", json={"message": "触发内部错误"})
        self.assertEqual(response.status_code, 200, response.text)
        events = _sse_events(response)
        errors = [data for name, data in events if name == "error"]
        self.assertEqual(len(errors), 1, events)
        self.assertEqual(errors[0].get("code"), "internal")
        self.assertEqual(errors[0].get("message"), "服务端内部出错了，请稍后再试")
        self.assertEqual([name for name, _ in events].count("done"), 1)
        self.assertEqual(events[-1][0], "done")
        for text in (response.text, self._all_logs_text()):
            self.assertNotIn("RuntimeError", text)
            self.assertNotIn("内部炸了", text)
            self.assertNotIn(TEST_KEY, text)
        self.assertEqual(self._latest_log().get("status"), "error")

    async def test_error_turn_does_not_pollute_history_and_can_retry(self):
        seen = {"count": 0}

        def responder(index, body, request):
            seen["count"] += 1
            if seen["count"] == 1:
                return httpx.Response(500, content=("上游故障 " + RAW_UPSTREAM_SECRET).encode("utf-8"))
            return _reply(body, content="第二次成功")

        first, _ = await self._post("第一问会失败", responder=responder)
        events = _sse_events(first)
        done = [data for name, data in events if name == "done"][0]
        cid = done.get("conversation_id")
        self.assertTrue(cid)
        self.assertEqual(chat_routes._conversations[cid]["messages"], [])
        log = self._latest_log()
        self.assertEqual(log.get("status"), "error")
        self.assertIn("model_failed", str(log.get("error") or ""))
        self.assertNotIn(RAW_UPSTREAM_SECRET, self._all_logs_text())
        self.assertNotIn(TEST_KEY, self._all_logs_text())

        second, second_fake = await self._post("第二问", conversation_id=cid, responder=responder)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(len(second_fake.requests), 1)
        sent_messages = second_fake.requests[0]["messages"]
        self.assertNotIn("第一问会失败", json.dumps(sent_messages, ensure_ascii=False))
        self.assertIn("第二次成功", _text_of(_sse_events(second)))
        history = chat_routes._conversations[cid]["messages"]
        self.assertEqual([item["role"] for item in history], ["user", "assistant"])
        self.assertEqual(history[0]["content"], "第二问")
        self.assertEqual(history[1]["content"], "第二次成功")

    # ─── AC-3 轮次、空正文、正文标记与收尾提示 ────────────────────────────────

    async def test_tool_round_limit_stops_tools_and_closes_at_max_rounds(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                calls = _tool_calls()
                response, fake = await self._post(
                    "一直调工具",
                    stream=stream,
                    responder=lambda index, body, request: _reply(body, tool_calls=calls),
                )
                events = _sse_events(response)
                self.assertEqual(len(fake.requests), chat_routes.MAX_TOOL_ROUNDS + 1)
                for index, request_body in enumerate(fake.requests):
                    has_tools = bool(request_body.get("tools"))
                    if index < chat_routes.MAX_TOOL_ROUNDS:
                        self.assertTrue(has_tools, f"第 {index + 1} 轮应带工具")
                    else:
                        self.assertFalse(has_tools, "最后一轮不应再给工具")
                self.assertEqual(sum(1 for name, _ in events if name == "tool.call"), chat_routes.MAX_TOOL_ROUNDS)
                self.assertEqual(sum(1 for name, _ in events if name == "tool.result"), chat_routes.MAX_TOOL_ROUNDS)
                self.assertIn(ROUND_LIMIT_NOTE, _text_of(events))
                self.assertEqual([name for name, _ in events].count("done"), 1)
                self.assertEqual(events[-1][0], "done")
                self.assertNotIn("DSML", response.text)
                self.assertNotIn(TEST_KEY, response.text)

    async def test_round_limit_note_is_persisted_in_history_and_turn_logs(self):
        calls = _tool_calls()
        response, _ = await self._post(
            "一直调工具", responder=lambda index, body, request: _reply(body, tool_calls=calls)
        )
        events = _sse_events(response)
        done = [data for name, data in events if name == "done"][0]
        cid = done.get("conversation_id")
        history = chat_routes._conversations[cid]["messages"]
        self.assertEqual(history[-1]["role"], "assistant")
        self.assertIn(ROUND_LIMIT_NOTE, history[-1]["content"])
        log = self._latest_log()
        self.assertEqual(log.get("status"), "ok")
        self.assertIn(ROUND_LIMIT_NOTE, log.get("answer") or "")

    async def test_empty_body_after_tool_result_reasks_once(self):
        def make_responder(always_empty: bool):
            def responder(index, body, request):
                if index == 0:
                    return _reply(body, tool_calls=_tool_calls())
                if index == 1:
                    return _reply(body, content="")
                return _reply(body, content="" if always_empty else "结论：已经查到了。")
            return responder

        for stream in (False, True):
            with self.subTest(stream=stream, case="then_answer"):
                response, fake = await self._post("空答一下", stream=stream, responder=make_responder(False))
                events = _sse_events(response)
                self.assertEqual(len(fake.requests), 3)
                second_sent = json.dumps(fake.requests[1]["messages"], ensure_ascii=False)
                self.assertNotIn("直接给出结论", second_sent)
                third_sent = json.dumps(fake.requests[2]["messages"], ensure_ascii=False)
                self.assertIn("直接给出结论", third_sent)
                self.assertEqual(third_sent.count("直接给出结论"), 1)
                self.assertIn("结论：已经查到了。", _text_of(events))
                self.assertEqual([name for name, _ in events].count("done"), 1)

            with self.subTest(stream=stream, case="still_empty"):
                # 催过一次仍为空也不再重复催：只针对模型发 3 次请求（含首次工具调用），只插入一次提醒。
                response, fake = await self._post("空答一下", stream=stream, responder=make_responder(True))
                events = _sse_events(response)
                self.assertEqual(len(fake.requests), 3)
                last_sent = json.dumps(fake.requests[-1]["messages"], ensure_ascii=False)
                self.assertEqual(last_sent.count("直接给出结论"), 1)
                self.assertEqual([name for name, _ in events].count("done"), 1)

    async def test_empty_body_twice_or_without_tools_ends_with_empty_note(self):
        for stream in (False, True):
            with self.subTest(stream=stream, case="twice"):
                def twice(index, body, request):
                    if index == 0:
                        return _reply(body, tool_calls=_tool_calls())
                    return _reply(body, content="")

                response, fake = await self._post("工具后连续空正文", stream=stream, responder=twice)
                events = _sse_events(response)
                self.assertEqual(len(fake.requests), 3)
                sent_after_reask = json.dumps(fake.requests[2]["messages"], ensure_ascii=False)
                self.assertEqual(sent_after_reask.count("直接给出结论"), 1)
                self.assertIn(EMPTY_NOTE, _text_of(events))
                self.assertEqual([name for name, _ in events].count("done"), 1)
                self.assertEqual(events[-1][0], "done")
                done = [data for name, data in events if name == "done"][0]
                cid = done.get("conversation_id")
                history = chat_routes._conversations[cid]["messages"]
                self.assertIn(EMPTY_NOTE, history[-1]["content"])
                log = self._latest_log()
                self.assertIn(EMPTY_NOTE, log.get("answer") or "")
                self.assertEqual(log.get("status"), "ok")

            with self.subTest(stream=stream, case="direct"):
                response, fake = await self._post(
                    "直接空正文", stream=stream, responder=lambda index, body, request: _reply(body, content="")
                )
                events = _sse_events(response)
                self.assertEqual(len(fake.requests), 1, "没有工具轮次时不应再催结论")
                self.assertIn(EMPTY_NOTE, _text_of(events))
                self.assertEqual([name for name, _ in events].count("done"), 1)

    async def test_dsml_body_markers_v4_and_v41_are_executed_and_never_leak(self):
        for stream in (False, True):
            for name, text in (("v4", _dsml_v4()), ("v41", _dsml_v41())):
                with self.subTest(stream=stream, format=name):
                    def responder(index, body, request, text=text):
                        if not any(item.get("role") == "tool" for item in body.get("messages") or []):
                            pieces = [text[:4], text[4:15], text[15:]] if stream else [text]
                            return _reply(body, content=text, pieces=pieces)
                        return _reply(body, content="查完了。")

                    response, fake = await self._post("看看组织", stream=stream, responder=responder)
                    events = _sse_events(response)
                    calls = [data for name_, data in events if name_ == "tool.call"]
                    self.assertEqual([item.get("name") for item in calls], ["list_organizations"])
                    self.assertEqual([name_ for name_, _ in events].count("tool.result"), 1)
                    self.assertNotIn("DSML", _text_of(events))
                    self.assertIn("我先查一下。", _text_of(events))
                    self.assertEqual([name_ for name_, _ in events].count("done"), 1)
                    done = [data for name_, data in events if name_ == "done"][0]
                    cid = done.get("conversation_id")
                    history = chat_routes._conversations[cid]["messages"]
                    self.assertNotIn("DSML", json.dumps(history, ensure_ascii=False))
                    self.assertNotIn("DSML", self._all_logs_text())
                    self.assertNotIn(TEST_KEY, self._all_logs_text())
                    self.assertEqual(len(fake.requests), 2)

    async def test_unparseable_dsml_retries_once_and_succeeds_with_structured_call(self):
        bad = "先看看<｜｜DSML｜｜ calls>乱写</｜｜DSML｜｜ calls>"

        def responder(index, body, request):
            if index == 0:
                return _reply(body, content=bad)
            if index == 1:
                return _reply(body, tool_calls=_tool_calls())
            return _reply(body, content="好了。")

        response, fake = await self._post("标记坏了", responder=responder)
        events = _sse_events(response)
        self.assertEqual(len(fake.requests), 3)
        sent = json.dumps(fake.requests[1]["messages"], ensure_ascii=False)
        self.assertIn("没有被识别成工具调用", sent)
        self.assertEqual(sent.count("没有被识别成工具调用"), 1)
        self.assertEqual([data.get("name") for name, data in events if name == "tool.call"], ["list_organizations"])
        self.assertIn("好了。", _text_of(events))
        self.assertNotIn("DSML", response.text)
        self.assertNotIn("DSML", self._all_logs_text())

    async def test_unparseable_dsml_final_failure_ends_with_leak_note_without_leak(self):
        bad = "先看看<｜｜DSML｜｜ calls>乱写</｜｜DSML｜｜ calls>"
        for stream in (False, True):
            with self.subTest(stream=stream):
                response, fake = await self._post(
                    "一直坏标记", stream=stream, responder=lambda index, body, request: _reply(body, content=bad)
                )
                events = _sse_events(response)
                self.assertEqual(len(fake.requests), 2)
                sent = json.dumps(fake.requests[1]["messages"], ensure_ascii=False)
                self.assertEqual(sent.count("没有被识别成工具调用"), 1)
                self.assertIn(LEAK_NOTE, _text_of(events))
                self.assertEqual([name for name, _ in events].count("done"), 1)
                self.assertEqual(events[-1][0], "done")
                self.assertNotIn("DSML", response.text)
                self.assertNotIn("DSML", self._all_logs_text())
                self.assertNotIn(TEST_KEY, self._all_logs_text())
                done = [data for name, data in events if name == "done"][0]
                cid = done.get("conversation_id")
                history = chat_routes._conversations[cid]["messages"]
                self.assertIn(LEAK_NOTE, history[-1]["content"])
                log = self._latest_log()
                self.assertIn(LEAK_NOTE, log.get("answer") or "")

    def test_closing_note_constants_do_not_contain_markup_or_key(self):
        self.assertEqual(LEAK_NOTE, chat_routes.LEAK_NOTE)
        self.assertNotIn("DSML", LEAK_NOTE)
        self.assertIn("模型没有返回内容", EMPTY_NOTE)
        self.assertEqual(chat_routes.MAX_TOOL_ROUNDS, 6)
        self.assertEqual(chat_routes.MAX_HISTORY, 20)
        self.assertIsNotNone(dsml.parse_dsml_calls(dsml.SAMPLE))


if __name__ == "__main__":
    unittest.main()
