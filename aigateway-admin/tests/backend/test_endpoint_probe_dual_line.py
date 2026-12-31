"""议题 #71：接入点连通性探测双线测试（页面接口 + ChatUI 读工具）。

测试方案：docs/test/71-测试接入点连通性.md。
本文件只放测试、测试数据与假网关/假模型剧本（Mock），不改实现：
- ChatUI 经真实 POST /api/chat 的 SSE 全链路调用 probe_endpoint，核对可达 2xx、非 2xx、不可达/超时与
  网关超时不挂起；结果口径与页面 probeVerdict 一致（2xx 才算真能用），不写库、不产生副作用；
- 无 probe.run 权限的角色在对话里调用 probe_endpoint 于执行前被拒，零网关/上游请求；
- 管理面 POST /api/endpoints/{id}/probe：无权限角色 403（页面按钮未按 canProbe 隐藏时靠接口拒绝）、
  未登录 401、非法编号 422，均不触发网关/上游请求；有权限角色只转发探测路径，探测前后各库不变；
- 网关超时/异常返回 502 且不挂起。
"""

from __future__ import annotations

import contextlib
import json
import time
import unittest
from unittest import mock

import httpx

import server.main as main
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from tests.backend.test_chat_error_closing import (
    _reply,
    _sse_events,
    _text_of,
)
from tests.backend.test_chat_tool_permissions import ChatToolPermissionBase

DENIED_ERROR = "当前账号没有该工具权限"
ADMIN_TOKEN = "test-admin-71-token"
SECRET_BASE_URL = "http://upstream-secret-71.internal"
SECRET_API_KEY = "sk-SENTINEL-71-upstream-key"


def _tool_calls(tool: str, arguments: dict | None = None, call_id: str | None = None) -> list[dict]:
    return [
        {
            "id": call_id or ("call_" + tool),
            "name": tool,
            "arguments": json.dumps(arguments or {}, ensure_ascii=False),
        }
    ]


def _probe_gateway_body(**overrides) -> dict:
    body = {
        "endpoint_id": "e1",
        "reachable": True,
        "status": 200,
        "elapsed_ms": 12,
        "error": None,
        "ttft_ms": None,
        "total_ms": None,
        "output_tokens": None,
        "tps": None,
        "probed_at": "2026-12-31T00:00:00Z",
        # 哨兵：网关就算多回字段，对话工具也只按白名单输出，不得把地址/凭证带进结果或日志。
        "base_url": SECRET_BASE_URL,
        "api_key": SECRET_API_KEY,
    }
    body.update(overrides)
    return body


@contextlib.contextmanager
def _fake_chat_gateway(responder):
    """替换 chat_tools 的同步 httpx.Client，记录发往网关的真实请求（方法、URL、头）。"""
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "method": request.method,
                "url": str(request.url),
                "path": request.url.path,
                "headers": dict(request.headers),
            }
        )
        result = responder(request)
        if isinstance(result, Exception):
            raise result
        return result

    original = chat_tools.httpx.Client

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return original(*args, transport=httpx.MockTransport(handler), **kwargs)

    with mock.patch.object(chat_tools.httpx, "Client", side_effect=factory):
        yield calls


class FakeAdminGateway:
    """管理面 _forward 用的异步网关客户端假实现，记录请求并可按剧本返回/抛错。"""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def request(self, method, url, headers=None, content=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "content": content,
            }
        )
        result = self.responder(method, url, headers, content)
        if isinstance(result, Exception):
            raise result
        return result


@contextlib.contextmanager
def _fake_admin_gateway(responder):
    gateway = FakeAdminGateway(responder)
    with mock.patch.object(main, "_gateway_client", side_effect=lambda timeout=10.0: gateway) as factory:
        yield gateway, factory


class ChatProbeEndpointEndToEndTests(ChatToolPermissionBase):
    # ─── AC-1：ChatUI probe_endpoint 可达 / 非 2xx / 不可达端到端 ─────────────

    async def test_chat_probe_endpoint_reachable_non_2xx_and_unreachable_end_to_end(self):
        self.role = "ops"
        self.ctx = {
            "account_id": "acc-ops",
            "login_name": "ops",
            "display_name": "Ops",
            "kind": "internal",
            "session_id": "s-ops",
        }
        cases = [
            ("reachable-200", {"reachable": True, "status": 200, "error": None}, True, 200, None),
            ("reachable-401", {"reachable": True, "status": 401, "error": None}, True, 401, None),
            ("reachable-400", {"reachable": True, "status": 400, "error": None}, True, 400, None),
            ("reachable-500", {"reachable": True, "status": 500, "error": None}, True, 500, None),
            ("unreachable-timeout", {"reachable": False, "status": None, "error": "timeout"}, False, None, "timeout"),
            ("unreachable-connect", {"reachable": False, "status": None, "error": "connect"}, False, None, "connect"),
        ]
        for stream in (False, True):
            for label, gateway_payload, expected_reachable, expected_status, expected_detail in cases:
                with self.subTest(stream=stream, case=label):
                    before = self._snapshots()
                    logs_before = self._log_count()
                    gateway_body = _probe_gateway_body(**gateway_payload)

                    def gateway_responder(request, body=gateway_body):
                        return httpx.Response(200, json=body)

                    def model_responder(index, body, request):
                        if index == 0:
                            return _reply(
                                body,
                                tool_calls=_tool_calls("probe_endpoint", {"endpoint_id": "e1"}),
                            )
                        return _reply(body, content="探测完成。")

                    with (
                        mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
                        _fake_chat_gateway(gateway_responder) as gateway_calls,
                    ):
                        started = time.monotonic()
                        response, fake = await self._post("测一下 e1", stream=stream, responder=model_responder)
                        elapsed = time.monotonic() - started

                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertLess(elapsed, 15.0, "探测结论必须在超时内返回，不能挂起")
                    events = _sse_events(response)
                    self.assertEqual([name for name, _ in events].count("done"), 1)
                    self.assertEqual(
                        [data for name, data in events if name == "tool.call"],
                        [{"name": "probe_endpoint", "args": {"endpoint_id": "e1"}}],
                    )
                    self.assertEqual(
                        [data for name, data in events if name == "tool.result"],
                        [{"name": "probe_endpoint", "ok": True}],
                    )

                    # 模型第二轮收到工具结果：可达/状态/原因口径与页面 probeVerdict 一致。
                    self.assertEqual(len(fake.requests), 2)
                    tool_messages = [msg for msg in fake.requests[1]["messages"] if msg.get("role") == "tool"]
                    self.assertEqual(len(tool_messages), 1)
                    tool_payload = json.loads(tool_messages[0]["content"])
                    self.assertTrue(tool_payload["ok"], tool_payload)
                    self.assertEqual(tool_payload["endpoint_id"], "e1")
                    self.assertEqual(tool_payload["reachable"], expected_reachable)
                    self.assertEqual(tool_payload["status"], expected_status)
                    self.assertEqual(tool_payload["detail"], expected_detail)
                    self.assertIn("2xx 才算真能用", tool_payload["note"], "非 2xx/不可达要明确提示不一定可用")
                    self.assertIn("不写熔断状态", tool_payload["note"])

                    # 网关只收到一次探测请求，路径与令牌正确；不触达配置/熔断/用量/路由写接口。
                    self.assertEqual(len(gateway_calls), 1)
                    self.assertEqual(gateway_calls[0]["method"], "POST")
                    self.assertEqual(gateway_calls[0]["path"], "/admin/endpoints/e1/probe")
                    self.assertEqual(gateway_calls[0]["url"], "http://127.0.0.1:18080/admin/endpoints/e1/probe")
                    self.assertEqual(gateway_calls[0]["headers"].get("authorization"), "Bearer " + ADMIN_TOKEN)

                    # 探测前后库内容不变（只新增一条对话日志）；响应、模型输入与日志不带网关多余字段。
                    self.assertEqual(self._snapshots(), before)
                    self.assertEqual(self._log_count(), logs_before + 1)
                    logged = self._latest_log_tool_calls()
                    self.assertEqual([item["name"] for item in logged], ["probe_endpoint"])
                    self.assertEqual([item["ok"] for item in logged], [True])
                    self.assertEqual(logged[0]["result"]["reachable"], expected_reachable)
                    self.assertEqual(logged[0]["result"]["status"], expected_status)
                    self.assertEqual(logged[0]["result"]["detail"], expected_detail)
                    haystack = response.text + json.dumps(fake.requests, ensure_ascii=False) + self._all_logs_text()
                    self.assertNotIn(SECRET_BASE_URL, haystack)
                    self.assertNotIn(SECRET_API_KEY, haystack)
                    self.assertIn("探测完成。", _text_of(events))

    async def test_chat_probe_endpoint_gateway_timeout_returns_promptly_without_side_effects(self):
        self.role = "ops"
        self.ctx = {
            "account_id": "acc-ops",
            "login_name": "ops",
            "display_name": "Ops",
            "kind": "internal",
            "session_id": "s-ops",
        }
        before = self._snapshots()
        logs_before = self._log_count()

        def gateway_responder(request):
            raise httpx.ReadTimeout("gateway timed out", request=request)

        def model_responder(index, body, request):
            if index == 0:
                return _reply(body, tool_calls=_tool_calls("probe_endpoint", {"endpoint_id": "e1"}))
            return _reply(body, content="探测超时，稍后再试。")

        with (
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
            _fake_chat_gateway(gateway_responder) as gateway_calls,
        ):
            started = time.monotonic()
            response, fake = await self._post("测一下 e1", stream=False, responder=model_responder)
            elapsed = time.monotonic() - started

        self.assertEqual(response.status_code, 200, response.text)
        self.assertLess(elapsed, 15.0, "网关超时必须及时收尾，不能挂起")
        events = _sse_events(response)
        self.assertEqual([name for name, _ in events].count("done"), 1)
        self.assertEqual(
            [data for name, data in events if name == "tool.result"],
            [{"name": "probe_endpoint", "ok": False}],
        )
        tool_messages = [msg for msg in fake.requests[1]["messages"] if msg.get("role") == "tool"]
        self.assertEqual(json.loads(tool_messages[0]["content"]), {"ok": False, "error": "网关不可达"})
        self.assertIn("这项查不到：网关不可达", response.text)
        self.assertEqual(len(gateway_calls), 1)
        self.assertEqual(self._snapshots(), before)
        self.assertEqual(self._log_count(), logs_before + 1)

    async def test_chat_probe_endpoint_gateway_errors_and_missing_id_are_readable(self):
        self.role = "ops"
        self.ctx = {
            "account_id": "acc-ops",
            "login_name": "ops",
            "display_name": "Ops",
            "kind": "internal",
            "session_id": "s-ops",
        }
        cases = [
            ("endpoint_not_found", 404, {"error": "endpoint_not_found"}, "网关返回 404"),
            ("gateway_unauthorized", 401, {"error": "admin_unauthorized"}, "网关返回 401"),
        ]
        for label, status, error_body, expected_error in cases:
            with self.subTest(case=label):
                def gateway_responder(request, status=status, error_body=error_body):
                    return httpx.Response(status, json=error_body)

                def model_responder(index, body, request):
                    if index == 0:
                        return _reply(body, tool_calls=_tool_calls("probe_endpoint", {"endpoint_id": "e1"}))
                    return _reply(body, content="测不了这个接入点。")

                with (
                    mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
                    _fake_chat_gateway(gateway_responder) as gateway_calls,
                ):
                    response, fake = await self._post("测一下 e1", responder=model_responder)
                self.assertEqual(response.status_code, 200, response.text)
                tool_messages = [msg for msg in fake.requests[1]["messages"] if msg.get("role") == "tool"]
                self.assertEqual(
                    json.loads(tool_messages[0]["content"]),
                    {"ok": False, "error": expected_error},
                )
                self.assertEqual(len(gateway_calls), 1)

        # 缺 endpoint_id：直接给定工具错误，不调网关。
        with (
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
            _fake_chat_gateway(lambda request: httpx.Response(200, json=_probe_gateway_body())) as gateway_calls,
        ):
            result = chat_tools.tool_probe_endpoint({})
        self.assertEqual(result, {"ok": False, "error": "要给一个接入点编号"})
        self.assertEqual(gateway_calls, [])

    # ─── AC-1/AC-2：无权限对话拒绝端到端，零网关/上游请求 ─────────────────

    async def test_chat_info_exposes_probe_endpoint_only_for_probe_run_roles(self):
        for role, expected in (
            ("platform_admin", True),
            ("ops", True),
            ("cost_admin", False),
            ("internal_readonly", False),
        ):
            with self.subTest(role=role):
                self.role = role
                response = await self.client.get("/api/chat/info")
                self.assertEqual(response.status_code, 200, response.text)
                tools = response.json()["tools"]
                self.assertEqual("probe_endpoint" in tools, expected, role)

    async def test_unauthorized_chat_probe_endpoint_denied_before_execution_with_zero_gateway_calls(self):
        for role in ("cost_admin", "internal_readonly"):
            for stream in (False, True):
                with self.subTest(role=role, stream=stream):
                    self.role = role
                    self.ctx = {
                        "account_id": "acc-" + role,
                        "login_name": role,
                        "display_name": role,
                        "kind": "internal",
                        "session_id": "s-" + role,
                    }
                    before = self._snapshots()
                    logs_before = self._log_count()
                    called: list[str] = []
                    original_run_tool = chat_routes.run_tool

                    def spy(name, args, role=None, account_id=None):
                        called.append(name)
                        return original_run_tool(name, args, role, account_id)

                    def model_responder(index, body, request):
                        if index == 0:
                            return _reply(
                                body,
                                tool_calls=_tool_calls("probe_endpoint", {"endpoint_id": "e1"}),
                            )
                        return _reply(body, content="当前账号没有探测权限。")

                    with (
                        mock.patch.object(chat_routes, "run_tool", side_effect=spy),
                        mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
                        _fake_chat_gateway(
                            lambda request: httpx.Response(200, json=_probe_gateway_body())
                        ) as gateway_calls,
                    ):
                        response, fake = await self._post("测一下 e1", stream=stream, responder=model_responder)

                    self.assertEqual(response.status_code, 200, response.text)
                    events = _sse_events(response)
                    self.assertEqual([name for name, _ in events].count("done"), 1)
                    self.assertEqual(
                        [data for name, data in events if name == "tool.call"],
                        [{"name": "probe_endpoint", "args": {"endpoint_id": "e1"}}],
                    )
                    self.assertEqual(
                        [data for name, data in events if name == "tool.result"],
                        [{"name": "probe_endpoint", "ok": False}],
                    )
                    self.assertIn("这项查不到：" + DENIED_ERROR, response.text)
                    self.assertEqual(called, [], "越权工具不得进入执行")
                    self.assertEqual(gateway_calls, [], "无权限对话探测不得触达网关或上游")
                    tool_messages = [msg for msg in fake.requests[1]["messages"] if msg.get("role") == "tool"]
                    self.assertEqual(
                        json.loads(tool_messages[0]["content"]),
                        {"ok": False, "error": DENIED_ERROR},
                    )
                    self.assertEqual(self._snapshots(), before)
                    self.assertEqual(self._log_count(), logs_before + 1)
                    logged = self._latest_log_tool_calls()
                    self.assertEqual([item["name"] for item in logged], ["probe_endpoint"])
                    self.assertEqual([item["ok"] for item in logged], [False])
                    self.assertEqual(logged[0]["result"], {"ok": False, "error": DENIED_ERROR})

                    # 拒绝后对话可继续，不影响其他功能。
                    done = [data for name, data in events if name == "done"][0]
                    follow, follow_fake = await self._post(
                        "继续",
                        conversation_id=done["conversation_id"],
                        stream=stream,
                        responder=lambda index, body, request: _reply(body, content="继续成功"),
                    )
                    self.assertEqual(follow.status_code, 200, follow.text)
                    self.assertEqual(len(follow_fake.requests), 1)
                    self.assertIn("继续成功", _text_of(_sse_events(follow)))


class EndpointProbeAdminApiTests(ChatToolPermissionBase):
    # ─── AC-2：页面按钮未按 canProbe 隐藏，以接口 403 + 零上游请求验收 ───────

    async def test_forbidden_roles_get_403_and_zero_gateway_or_upstream_request(self):
        for role in (
            "cost_admin",
            "internal_readonly",
            "internal_member",
            "org_admin",
            "org_member",
            "machine",
        ):
            with self.subTest(role=role):
                self.role = role
                self.ctx = {
                    "account_id": "acc-" + role,
                    "login_name": role,
                    "display_name": role,
                    "kind": "external" if role.startswith("org_") else "internal",
                    "session_id": "s-" + role,
                }
                before = self._snapshots()
                with (
                    mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
                    _fake_admin_gateway(
                        lambda *args: httpx.Response(200, json=_probe_gateway_body())
                    ) as (gateway, factory),
                ):
                    response = await self.client.post("/api/endpoints/e1/probe", json={"stream": False})
                self.assertEqual(response.status_code, 403, (role, response.text))
                body = response.json()
                self.assertEqual(body.get("error"), "forbidden", (role, body))
                self.assertEqual(body.get("action"), "probe.run", (role, body))
                self.assertEqual(body.get("message"), "当前账号没有该操作权限。", (role, body))
                self.assertEqual(gateway.calls, [], (role, "被拒时不得转发网关或触达上游"))
                self.assertEqual(factory.call_count, 0, (role, "被拒时不应创建网关客户端"))
                self.assertEqual(self._snapshots(), before)

    async def test_allowed_roles_forward_probe_only_and_leave_state_unchanged(self):
        probe_body = {
            "endpoint_id": "e1",
            "reachable": True,
            "status": 200,
            "elapsed_ms": 9,
            "error": None,
            "ttft_ms": 120,
            "total_ms": 300,
            "output_tokens": 40,
            "tps": 222.2,
            "probed_at": "2026-12-31T00:00:00Z",
        }
        for role in ("platform_admin", "ops"):
            for stream in (False, True):
                with self.subTest(role=role, stream=stream):
                    self.role = role
                    self.ctx = {
                        "account_id": "acc-" + role,
                        "login_name": role,
                        "display_name": role,
                        "kind": "internal",
                        "session_id": "s-" + role,
                    }
                    payload = {"stream": stream}
                    before = self._snapshots()
                    with (
                        mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
                        _fake_admin_gateway(
                            lambda method, url, headers, content, body=probe_body: httpx.Response(200, json=body)
                        ) as (gateway, factory),
                    ):
                        response = await self.client.post("/api/endpoints/e1/probe", json=payload)

                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), probe_body)
                    self.assertEqual(len(gateway.calls), 1)
                    call = gateway.calls[0]
                    self.assertEqual(call["method"], "POST")
                    self.assertEqual(call["url"], "http://127.0.0.1:18080/admin/endpoints/e1/probe")
                    self.assertEqual(call["headers"].get("Authorization"), "Bearer " + ADMIN_TOKEN)
                    self.assertEqual(call["headers"].get("Accept"), "application/json")
                    self.assertEqual(json.loads(call["content"].decode("utf-8")), payload)
                    # 流式探测最长 30 秒，管理面转发超时固定为 35 秒。
                    self.assertEqual(factory.call_args.args, (35.0,))
                    # 探测只转发探测路径，不调用配置/熔断/用量/路由或重载接口；各库前后不变。
                    self.assertEqual(
                        [item["url"] for item in gateway.calls],
                        ["http://127.0.0.1:18080/admin/endpoints/e1/probe"],
                    )
                    self.assertEqual(self._snapshots(), before)

    async def test_gateway_endpoint_not_found_is_forwarded_without_state_change(self):
        self.role = "ops"
        self.ctx = {
            "account_id": "acc-ops",
            "login_name": "ops",
            "display_name": "Ops",
            "kind": "internal",
            "session_id": "s-ops",
        }
        before = self._snapshots()
        with (
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
            _fake_admin_gateway(
                lambda *args: httpx.Response(404, json={"error": "endpoint_not_found"})
            ) as (gateway, _factory),
        ):
            response = await self.client.post("/api/endpoints/e1/probe", json={"stream": False})
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json(), {"error": "endpoint_not_found"})
        self.assertEqual(len(gateway.calls), 1)
        self.assertEqual(self._snapshots(), before)

    async def test_invalid_endpoint_id_and_unauthenticated_rejected_before_gateway(self):
        self.role = "ops"
        self.ctx = {
            "account_id": "acc-ops",
            "login_name": "ops",
            "display_name": "Ops",
            "kind": "internal",
            "session_id": "s-ops",
        }
        with (
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
            _fake_admin_gateway(
                lambda *args: httpx.Response(200, json=_probe_gateway_body())
            ) as (gateway, factory),
        ):
            invalid = await self.client.post("/api/endpoints/BAD%20ID/probe", json={})
            session, role = mock.patch.object(main, "_session", return_value=None), mock.patch.object(
                main, "_role_of", return_value="ops"
            )
            with session, role:
                unauthenticated = await self.client.post("/api/endpoints/e1/probe", json={})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(invalid.json(), {"error": "invalid_endpoint_id"})
        self.assertEqual(unauthenticated.status_code, 401, unauthenticated.text)
        self.assertEqual(unauthenticated.json(), {"error": "unauthenticated"})
        self.assertEqual(gateway.calls, [])
        self.assertEqual(factory.call_count, 0)

    async def test_gateway_timeout_returns_502_promptly_without_side_effects(self):
        self.role = "ops"
        self.ctx = {
            "account_id": "acc-ops",
            "login_name": "ops",
            "display_name": "Ops",
            "kind": "internal",
            "session_id": "s-ops",
        }
        before = self._snapshots()

        def gateway_responder(method, url, headers, content):
            raise httpx.ReadTimeout("gateway timed out")

        with (
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
            _fake_admin_gateway(gateway_responder) as (gateway, _factory),
        ):
            started = time.monotonic()
            response = await self.client.post("/api/endpoints/e1/probe", json={"stream": False})
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 15.0, "网关超时必须及时返回 502，不能挂起")
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json(), {"error": "gateway_unreachable", "detail": "ReadTimeout"})
        self.assertEqual(len(gateway.calls), 1)
        self.assertEqual(self._snapshots(), before)


if __name__ == "__main__":
    unittest.main()
