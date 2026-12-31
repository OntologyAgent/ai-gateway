"""议题 #79：选路预演结果（对话线只读工具与双线对齐）管理面后端测试。

测试方案：`docs/test/79-选路预演结果.md`。本文件只放测试与假网关（本地 HTTP）夹具，
不改实现。覆盖：
- AC-1 / AC-2：`/api/routes/preview` 与对话工具 `preview_route` 共用同一预演与投影，
  `reason_text` / 候选 `blocked_reason_text` 文案映射、`snapshot` 待重载提示与降级、
  密钥归属解析、`key_allowed_models` 兼容与旧字段/错误码不变；
- AC-3：`preview_route` 声明、`config.read` 动作映射、角色裁剪与执行前拒绝、A2UI 摘要/表格
  与行数上限、对话日志脱敏记录、只读无审计副作用；
- 历史守卫：既有 `routes_for_model` 声明/映射/返回不变，预演调用顺序与只读接口不变。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from tests.backend.portal_fixture import PortalTestBase

ADMIN_AUTH = "preview-header-79"
INTERNAL_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")
DENIED_ROLES = ("internal_member", "org_admin", "org_member", "machine")

# 设计列出的原因代码与中文口径（文案只说事实，不猜测）。测试方案固定该映射，
# 页面接口的 reason_text 与候选 blocked_reason_text 共用同一份。
REASON_TEXT = {
    "selected": "已命中接入点",
    "model_not_registered": "模型不在已加载快照中",
    "no_loaded_endpoints": "模型组存在但已加载快照中没有可用接入点",
    "registry_not_configured": "网关未加载登记库快照",
    "model_not_visible": "模型对当前组织不可见或未发布",
    "model_not_allowed_for_key": "密钥不允许使用该模型",
    "no_compatible_endpoint": "已加载接入点均不支持该入口协议",
    "failover_disabled": "故障转移已关闭，首选接入点不可用",
    "all_circuits_open": "候选接入点熔断已打开",
    "circuit_open": "熔断已打开",
    "entry_format_mismatch": "接入点协议与入口协议不匹配",
    "cross_provider_disabled": "跨服务商已关闭，该接入点不在当前服务商候选内",
}

SNAPSHOT_SYNCED = {
    "registry_loaded": True,
    "endpoint_count": 2,
    "content_hash": "hash-SENTINEL-79",
    "loaded_at": "2026-12-30T00:00:00Z",
    "db_sampled_at": "2026-12-30T00:00:01Z",
    "db_endpoint_count": 2,
    "db_content_hash": "hash-SENTINEL-79",
    "in_sync": True,
    "changed_categories": [],
    "db_error": None,
    "db_error_text": None,
    "diagnostics": ["diag-SENTINEL-79"],
}
SNAPSHOT_PENDING = {
    **SNAPSHOT_SYNCED,
    "loaded_at": "2026-12-30T01:02:03Z",
    "in_sync": False,
    "changed_categories": ["endpoints", "routing"],
    "db_error_text": None,
}
EXPECTED_SNAPSHOT_SYNCED = {
    "loaded_at": "2026-12-30T00:00:00Z",
    "in_sync": True,
    "needs_reload": False,
    "changed_categories": [],
    "db_error_text": None,
}
EXPECTED_SNAPSHOT_PENDING = {
    "loaded_at": "2026-12-30T01:02:03Z",
    "in_sync": False,
    "needs_reload": True,
    "changed_categories": ["endpoints", "routing"],
    "db_error_text": None,
}


def _candidate(
    endpoint_id: str,
    *,
    provider: str = "p-a",
    native_format: str = "anthropic_messages",
    upstream_model: str | None = None,
    priority: int = 20,
    circuit_state: str = "closed",
    selected: bool = False,
    blocked_reason: str | None = None,
) -> dict:
    return {
        "endpoint_id": endpoint_id,
        "provider": provider,
        "native_format": native_format,
        "upstream_model": upstream_model or (endpoint_id + "-upstream"),
        "priority": priority,
        "circuit_state": circuit_state,
        "selected": selected,
        "blocked_reason": blocked_reason,
    }


def _preview_body(
    model: str = "m-alpha",
    *,
    entry_format: str = "anthropic_messages",
    selected_endpoint_id: str | None = "e-a",
    reason: str = "selected",
    visible: bool = True,
    failover_enabled: bool = True,
    allow_cross_provider: bool = True,
    candidates: list[dict] | None = None,
) -> dict:
    if candidates is None:
        candidates = [
            _candidate("e-a", priority=20, selected=selected_endpoint_id == "e-a", blocked_reason=None),
            _candidate("e-b", native_format="openai_chat", priority=10, circuit_state="open", blocked_reason="circuit_open"),
        ]
    return {
        "model": model,
        "entry_format": entry_format,
        "mode": "registry",
        "selected_endpoint_id": selected_endpoint_id,
        "reason": reason,
        "visible": visible,
        "failover_enabled": failover_enabled,
        "allow_cross_provider": allow_cross_provider,
        "candidates": candidates,
    }


def _candidate_projection(raw: dict) -> dict:
    projected = dict(raw)
    code = raw.get("blocked_reason")
    projected["blocked_reason_text"] = REASON_TEXT.get(code) if code else None
    return projected


def _page_projection(raw: dict, snapshot: dict | None) -> dict:
    projected = dict(raw)
    reason = raw.get("reason")
    projected["reason_text"] = REASON_TEXT.get(reason) if isinstance(reason, str) else None
    projected["candidates"] = [_candidate_projection(item) for item in raw.get("candidates") or []]
    projected["snapshot"] = snapshot
    return projected


class FakePreviewGateway:
    """本地假网关：记录方法/路径/头/体，按配置返回 `/admin/snapshot` 与 `/admin/route-preview`。"""

    def __init__(self) -> None:
        outer = self
        self.calls: list[dict] = []
        self.preview_calls: list[dict] = []
        self.lock = threading.Lock()
        self.snapshot: tuple[int, dict] = (200, dict(SNAPSHOT_SYNCED))
        self.routes: tuple[int, dict] = (
            200,
            {
                "loaded_at": "2026-12-30T00:00:00Z",
                "content_hash": "hash-SENTINEL-79",
                "groups": [
                    {
                        "model": "m-alpha",
                        "endpoints": [
                            {
                                "id": "e-a",
                                "provider_id": "p-a",
                                "upstream_model": "e-a-upstream",
                                "priority": 20,
                                "native_format": "anthropic_messages",
                            }
                        ],
                    }
                ],
            },
        )
        self.preview_handler = lambda body: (200, _preview_body(str(body.get("model") or "m-alpha")))

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self):
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except ValueError:
                    body = None
                record = {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                }
                with outer.lock:
                    outer.calls.append(record)
                    if self.command == "GET" and self.path == "/admin/snapshot":
                        status, payload = outer.snapshot
                    elif self.command == "GET" and self.path == "/admin/routes":
                        status, payload = outer.routes
                    elif self.command == "POST" and self.path == "/admin/route-preview":
                        outer.preview_calls.append(body)
                        status, payload = outer.preview_handler(body)
                    else:
                        status, payload = 404, {"error": "not_found"}
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *args):  # noqa: D401
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_port

    def reset_calls(self) -> None:
        with self.lock:
            self.calls.clear()
            self.preview_calls.clear()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class RoutePreviewTestBase(PortalTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.patches.remove(self.gateway_patch)
        self.gateway_patch.stop()
        self.gateway = FakePreviewGateway()
        self.addCleanup(self.gateway.stop)
        extra = [
            mock.patch.object(main_module(), "GATEWAY_BASE_URL", self.gateway.base),
            mock.patch.object(main_module(), "GATEWAY_ADMIN_TOKEN", ADMIN_AUTH),
            mock.patch.dict(
                os.environ,
                {"NO_PROXY": "127.0.0.1,localhost,::1", "no_proxy": "127.0.0.1,localhost,::1"},
            ),
        ]
        for patcher in extra:
            patcher.start()
            self.patches.append(patcher)
        self.role_accounts = {"platform_admin": self.root_id}
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, "
            "user_id, organization_id, team_id, project_id) VALUES "
            "('k-preview','t1','hash-preview-79',1,'agw-pv',?,'sub-a','org-a','tm-a','p-a')",
            ('["m-alpha"]',),
        )
        conn.commit()
        conn.close()

    def _use_role(self, role: str) -> None:
        account = self.role_accounts.get(role)
        if account is None:
            account = self.create_internal_account("pv-" + role, role)
            self.role_accounts[role] = account
        self.use_account(account, "internal")

    async def _page(self, payload: dict):
        return await self.client.post("/api/routes/preview", json=payload)

    async def _tool(self, args: dict, role: str = "platform_admin") -> dict:
        # 与真实 SSE 路径一致：run_tool 在线程里执行（共享函数若是 async 也能 asyncio.run）。
        return await asyncio.to_thread(chat_routes.run_tool, "preview_route", args, role)

    def _db_fingerprint(self) -> dict:
        return {
            name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            for name, path in (
                ("admin", self.admin),
                ("registry", self.registry),
                ("keys", self.keys),
                ("usage", self.usage),
            )
        }


def main_module():
    import server.main as main

    return main


class RoutePreviewProjectionTests(RoutePreviewTestBase):
    async def test_reason_text_and_blocked_reason_text_cover_all_design_codes(self) -> None:
        self._use_role("platform_admin")
        for code, expected in REASON_TEXT.items():
            with self.subTest(code=code):
                selected = "e-a" if code == "selected" else None
                raw = _preview_body(
                    reason=code,
                    selected_endpoint_id=selected,
                    visible=code != "model_not_visible",
                    candidates=[
                        _candidate(
                            "e-a",
                            selected=code == "selected",
                            blocked_reason=None if code == "selected" else code,
                        ),
                        _candidate("e-b", blocked_reason=None),
                    ],
                )
                self.gateway.preview_handler = lambda body, raw=raw: (200, raw)
                self.gateway.snapshot = (200, dict(SNAPSHOT_SYNCED))
                self.gateway.reset_calls()
                response = await self._page({"model": "m-alpha"})
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()
                self.assertEqual(data, _page_projection(raw, EXPECTED_SNAPSHOT_SYNCED))
                self.assertEqual(data["reason"], code)
                self.assertEqual(data["reason_text"], expected)
                self.assertEqual(
                    data["candidates"][0]["blocked_reason"],
                    None if code == "selected" else code,
                )
                self.assertEqual(
                    data["candidates"][0]["blocked_reason_text"],
                    None if code == "selected" else expected,
                )
                self.assertIsNone(data["candidates"][1]["blocked_reason_text"])
                self.assertEqual(data["candidates"][1]["blocked_reason"], None)

    async def test_snapshot_pending_reload_unavailable_and_call_order(self) -> None:
        self._use_role("internal_readonly")
        raw = _preview_body()

        # 待重载：只投影规定的五个字段，不透传额外键与敏感哨兵。
        self.gateway.snapshot = (200, dict(SNAPSHOT_PENDING))
        self.gateway.preview_handler = lambda body: (200, raw)
        self.gateway.reset_calls()
        response = await self._page({"model": "m-alpha"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["snapshot"], EXPECTED_SNAPSHOT_PENDING)
        self.assertTrue(data["snapshot"]["needs_reload"])
        self.assertEqual(set(data["snapshot"]), set(EXPECTED_SNAPSHOT_PENDING))
        self.assertNotIn("SENTINEL-79", response.text)
        methods = [(item["method"], item["path"]) for item in self.gateway.calls]
        self.assertEqual(
            methods,
            [("GET", "/admin/snapshot"), ("POST", "/admin/route-preview")],
            "必须先查快照再查预演，最后一次调用是预演",
        )
        self.assertEqual(self.gateway.preview_calls[-1]["model"], "m-alpha")
        for call in self.gateway.calls:
            self.assertEqual(
                call["headers"].get("Authorization") or call["headers"].get("authorization"),
                "Bearer " + ADMIN_AUTH,
            )

        # 快照不可用：降级为 snapshot=null，不影响预演结果。
        self.gateway.snapshot = (500, {"error": "snapshot_boom"})
        self.gateway.reset_calls()
        degraded = await self._page({"model": "m-alpha"})
        self.assertEqual(degraded.status_code, 200, degraded.text)
        body = degraded.json()
        self.assertIsNone(body["snapshot"])
        self.assertEqual(body["selected_endpoint_id"], "e-a")
        self.assertEqual(body["reason"], "selected")
        self.assertEqual(
            [(item["method"], item["path"]) for item in self.gateway.calls],
            [("GET", "/admin/snapshot"), ("POST", "/admin/route-preview")],
        )
        tool = await self._tool({"model": "m-alpha"}, role="internal_readonly")
        self.assertTrue(tool.get("ok"), tool)
        self.assertIsNone(tool["snapshot"])

        # 已同步快照：needs_reload=false。
        self.gateway.snapshot = (200, dict(SNAPSHOT_SYNCED))
        synced = await self._page({"model": "m-alpha"})
        self.assertEqual(synced.status_code, 200, synced.text)
        self.assertEqual(synced.json()["snapshot"], EXPECTED_SNAPSHOT_SYNCED)
        self.assertFalse(synced.json()["snapshot"]["needs_reload"])

    async def test_tool_matches_page_api_for_same_inputs_across_scenarios(self) -> None:
        scenarios = [
            ("selected", {"model": "m-alpha", "org_id": "org-a", "entry_format": "anthropic_messages"}),
            ("pending_reload_selected", {"model": "m-alpha", "org_id": "org-a", "entry_format": "openai_chat"}),
            ("no_loaded_endpoints", {"model": "g-empty"}),
            ("model_not_visible", {"model": "g-hidden", "org_id": "org-b"}),
            ("model_not_registered", {"model": "g-missing"}),
            (
                "no_compatible_endpoint",
                {"model": "g-proto", "org_id": "org-a", "entry_format": "openai_responses"},
            ),
            ("model_not_allowed_for_key", {"model": "m-alpha", "key_id": "k-preview"}),
            ("registry_not_configured", {"model": "m-alpha"}),
        ]
        for name, args in scenarios:
            with self.subTest(scenario=name):
                snapshot = EXPECTED_SNAPSHOT_SYNCED
                reasons = {
                    "selected": (
                        "selected",
                        "e-a",
                        True,
                        [_candidate("e-a", selected=True), _candidate("e-b", native_format="openai_chat", blocked_reason="circuit_open", circuit_state="open")],
                    ),
                    "pending_reload_selected": (
                        "selected",
                        "e-b",
                        True,
                        [_candidate("e-a", blocked_reason="circuit_open", circuit_state="open"), _candidate("e-b", native_format="openai_chat", selected=True)],
                    ),
                    "no_loaded_endpoints": ("no_loaded_endpoints", None, True, []),
                    "model_not_visible": (
                        "model_not_visible",
                        None,
                        False,
                        [_candidate("e-h1", blocked_reason="model_not_visible"), _candidate("e-h2", blocked_reason="model_not_visible")],
                    ),
                    "model_not_registered": ("model_not_registered", None, False, []),
                    "no_compatible_endpoint": (
                        "no_compatible_endpoint",
                        None,
                        True,
                        [
                            _candidate("e-resp", native_format="openai_responses", blocked_reason="entry_format_mismatch"),
                            _candidate("e-other", provider="p-b", blocked_reason="cross_provider_disabled"),
                        ],
                    ),
                    "model_not_allowed_for_key": (
                        "model_not_allowed_for_key",
                        None,
                        False,
                        [_candidate("e-a", blocked_reason="model_not_allowed_for_key")],
                    ),
                    "registry_not_configured": ("registry_not_configured", None, False, []),
                }
                reason, selected, visible, candidates = reasons[name]
                raw = _preview_body(
                    args["model"],
                    entry_format=args.get("entry_format") or "anthropic_messages",
                    selected_endpoint_id=selected,
                    reason=reason,
                    visible=visible,
                    candidates=candidates,
                )
                if name == "pending_reload_selected":
                    self.gateway.snapshot = (200, dict(SNAPSHOT_PENDING))
                    snapshot = EXPECTED_SNAPSHOT_PENDING
                elif name == "registry_not_configured":
                    self.gateway.snapshot = (404, {"error": "registry_not_configured"})
                    snapshot = None
                else:
                    self.gateway.snapshot = (200, dict(SNAPSHOT_SYNCED))
                if name == "model_not_allowed_for_key":
                    def handler(body):
                        assert body.get("org_id") == "org-a", body
                        assert body.get("key_allowed_models") == '["m-alpha"]', body
                        return 200, raw
                    self.gateway.preview_handler = handler
                else:
                    self.gateway.preview_handler = lambda body, raw=raw: (200, raw)
                self.gateway.reset_calls()

                page_response = await self._page(args)
                self.assertEqual(page_response.status_code, 200, page_response.text)
                page = page_response.json()
                tool = await self._tool(args)
                self.assertTrue(tool.get("ok"), tool)
                self.assertEqual(page, _page_projection(raw, snapshot), name)

                for key in (
                    "selected_endpoint_id",
                    "reason",
                    "reason_text",
                    "visible",
                    "candidates",
                    "snapshot",
                ):
                    self.assertEqual(tool.get(key), page.get(key), (name, key))
                for candidate in tool["candidates"]:
                    self.assertEqual(
                        set(candidate),
                        {
                            "endpoint_id",
                            "provider",
                            "native_format",
                            "upstream_model",
                            "priority",
                            "circuit_state",
                            "selected",
                            "blocked_reason",
                            "blocked_reason_text",
                        },
                        name,
                    )
                note = tool.get("note")
                self.assertIsInstance(note, str, tool)
                for phrase in ("已加载快照", "只读", "不发真实请求"):
                    self.assertIn(phrase, note, (name, note))

                # 两条线各调用一次快照 + 一次预演，顺序一致，载荷一致。
                self.assertEqual(
                    [(item["method"], item["path"]) for item in self.gateway.calls],
                    [
                        ("GET", "/admin/snapshot"),
                        ("POST", "/admin/route-preview"),
                        ("GET", "/admin/snapshot"),
                        ("POST", "/admin/route-preview"),
                    ],
                    name,
                )
                self.assertEqual(len(self.gateway.preview_calls), 2, name)
                self.assertEqual(self.gateway.preview_calls[0], self.gateway.preview_calls[1], name)
                sent = self.gateway.preview_calls[0]
                self.assertEqual(sent["model"], args["model"], name)
                self.assertEqual(
                    sent["entry_format"], args.get("entry_format") or "anthropic_messages", name
                )

    async def test_key_id_resolution_precedence_and_tool_rejects_spoofed_key_allowed_models(self) -> None:
        self._use_role("platform_admin")
        raw = _preview_body()
        self.gateway.preview_handler = lambda body: (200, raw)
        self.gateway.reset_calls()

        # key_id 解析出组织与可用模型；页面与工具转发一致。
        page = await self._page({"model": "m-alpha", "key_id": "k-preview"})
        self.assertEqual(page.status_code, 200, page.text)
        tool = await self._tool({"model": "m-alpha", "key_id": "k-preview"})
        self.assertTrue(tool.get("ok"), tool)
        self.assertEqual(len(self.gateway.preview_calls), 2)
        self.assertEqual(self.gateway.preview_calls[0], self.gateway.preview_calls[1])
        sent = self.gateway.preview_calls[0]
        self.assertEqual(sent["org_id"], "org-a")
        self.assertEqual(sent["key_allowed_models"], '["m-alpha"]')

        # 显式 org_id 优先于密钥归属；旧页面入参 key_allowed_models 仍兼容。
        self.gateway.reset_calls()
        legacy = await self._page(
            {
                "model": "m-alpha",
                "key_id": "k-preview",
                "org_id": "org-b",
                "key_allowed_models": '["legacy-model"]',
            }
        )
        self.assertEqual(legacy.status_code, 200, legacy.text)
        sent = self.gateway.preview_calls[0]
        self.assertEqual(sent["org_id"], "org-b")
        self.assertEqual(sent["key_allowed_models"], '["legacy-model"]')

        # 工具不接受调用方直接给 key_allowed_models：调用方伪造值不得进入网关载荷。
        self.gateway.reset_calls()
        spoof = await self._tool(
            {"model": "m-alpha", "key_allowed_models": '["spoof-*"]'}
        )
        self.assertTrue(spoof.get("ok"), spoof)
        sent = self.gateway.preview_calls[0]
        self.assertNotIn("key_allowed_models", sent)
        self.assertNotIn("spoof-*", json.dumps(sent, ensure_ascii=False))

        self.gateway.reset_calls()
        spoof_with_key = await self._tool(
            {"model": "m-alpha", "key_id": "k-preview", "key_allowed_models": '["spoof-*"]'}
        )
        self.assertTrue(spoof_with_key.get("ok"), spoof_with_key)
        sent = self.gateway.preview_calls[0]
        self.assertEqual(sent["key_allowed_models"], '["m-alpha"]')
        self.assertNotIn("spoof-*", json.dumps(sent, ensure_ascii=False))

        # 未知 key_id：页面 404 key_not_found 不变；工具返回 ok=false 中文原因且不调预演。
        self.gateway.reset_calls()
        missing_page = await self._page({"model": "m-alpha", "key_id": "no-such-key"})
        self.assertEqual(missing_page.status_code, 404, missing_page.text)
        self.assertEqual(
            missing_page.json(), {"error": "key_not_found", "detail": "no-such-key"}
        )
        missing_tool = await self._tool({"model": "m-alpha", "key_id": "no-such-key"})
        self.assertFalse(missing_tool.get("ok"), missing_tool)
        self.assertIn("密钥", missing_tool["error"])
        self.assertEqual(self.gateway.preview_calls, [])

    async def test_invalid_inputs_page_errors_unchanged_and_tool_chinese_errors(self) -> None:
        self._use_role("platform_admin")
        self.gateway.reset_calls()

        bad_json = await self.client.post("/api/routes/preview", content="not json")
        self.assertEqual(bad_json.status_code, 422)
        self.assertEqual(bad_json.json()["error"], "invalid_json")

        missing_model = await self._page({})
        self.assertEqual(missing_model.status_code, 422)
        self.assertEqual(
            missing_model.json(), {"error": "invalid_parameters", "detail": "model 必填"}
        )
        blank_model = await self._page({"model": "   "})
        self.assertEqual(blank_model.status_code, 422)
        self.assertEqual(blank_model.json()["error"], "invalid_parameters")

        bad_format = await self._page({"model": "m-alpha", "entry_format": "bad"})
        self.assertEqual(bad_format.status_code, 422)
        self.assertEqual(bad_format.json(), {"error": "invalid_entry_format"})

        self.assertEqual(self.gateway.preview_calls, [], "非法入参不得调用网关预演")
        for args, keyword in (
            ({}, "模型"),
            ({"model": ""}, "模型"),
            ({"model": "m-alpha", "entry_format": "bad"}, "协议"),
        ):
            with self.subTest(args=args):
                result = await self._tool(args)
                self.assertFalse(result.get("ok"), result)
                self.assertIn(keyword, str(result.get("error")), result)
        self.assertEqual(self.gateway.preview_calls, [])

        # 未配置网关管理令牌：页面 503 admin_token_not_configured 不变；工具中文原因。
        with mock.patch.object(main_module(), "GATEWAY_ADMIN_TOKEN", ""):
            no_token_page = await self._page({"model": "m-alpha"})
            self.assertEqual(no_token_page.status_code, 503)
            self.assertEqual(no_token_page.json(), {"error": "admin_token_not_configured"})
            no_token_tool = await self._tool({"model": "m-alpha"})
            self.assertFalse(no_token_tool.get("ok"), no_token_tool)
            self.assertTrue(
                any(word in no_token_tool["error"] for word in ("令牌", "网关")),
                no_token_tool,
            )

    async def test_gateway_errors_keep_page_shapes_and_return_tool_chinese_reasons(self) -> None:
        self._use_role("platform_admin")

        def preview_failure(status, payload):
            self.gateway.preview_handler = lambda body: (status, payload)

        # 网关 401：页面 503 gateway_auth_failed（不泄露令牌）；工具中文原因。
        preview_failure(401, {"error": "invalid_admin_token"})
        auth_page = await self._page({"model": "m-alpha"})
        self.assertEqual(auth_page.status_code, 503, auth_page.text)
        self.assertEqual(auth_page.json(), {"error": "gateway_auth_failed"})
        self.assertNotIn(ADMIN_AUTH, auth_page.text)
        auth_tool = await self._tool({"model": "m-alpha"})
        self.assertFalse(auth_tool.get("ok"), auth_tool)
        self.assertTrue(
            any(word in auth_tool["error"] for word in ("令牌", "网关")), auth_tool
        )

        # 网关 5xx：页面 502 gateway_rejected 不变；工具 ok=false 中文原因。
        preview_failure(500, {"error": "gateway_down_SENTINEL_79"})
        rejected_page = await self._page({"model": "m-alpha"})
        self.assertEqual(rejected_page.status_code, 502, rejected_page.text)
        self.assertEqual(
            rejected_page.json(),
            {"error": "gateway_rejected", "detail": "gateway_down_SENTINEL_79"},
        )
        rejected_tool = await self._tool({"model": "m-alpha"})
        self.assertFalse(rejected_tool.get("ok"), rejected_tool)
        self.assertTrue(
            any("\u4e00" <= char <= "\u9fff" for char in str(rejected_tool["error"])),
            rejected_tool,
        )

        # 网关不可达：页面 502 gateway_unreachable 不变；工具中文原因。
        self.gateway.preview_handler = lambda body: (200, _preview_body())
        with mock.patch.object(main_module(), "GATEWAY_BASE_URL", "http://127.0.0.1:1"):
            down_page = await self._page({"model": "m-alpha"})
            self.assertEqual(down_page.status_code, 502, down_page.text)
            self.assertEqual(down_page.json()["error"], "gateway_unreachable")
            down_tool = await self._tool({"model": "m-alpha"})
            self.assertFalse(down_tool.get("ok"), down_tool)
            self.assertIn("网关", down_tool["error"])

    async def test_preview_has_no_side_effects_and_no_new_audit_event(self) -> None:
        self._use_role("platform_admin")
        self.gateway.preview_handler = lambda body: (200, _preview_body())
        before = self._db_fingerprint()
        calls_before = len(self.gateway.calls)
        await self._page({"model": "m-alpha", "key_id": "k-preview"})
        tool = await self._tool({"model": "m-alpha", "key_id": "k-preview"})
        self.assertTrue(tool.get("ok"), tool)
        self.assertEqual(self._db_fingerprint(), before, "预演不得写管理库 / 登记库 / 密钥库 / 用量库")
        new_calls = self.gateway.calls[calls_before:]
        self.assertEqual(
            [(item["method"], item["path"]) for item in new_calls],
            [
                ("GET", "/admin/snapshot"),
                ("POST", "/admin/route-preview"),
                ("GET", "/admin/snapshot"),
                ("POST", "/admin/route-preview"),
            ],
            "预演只允许读取快照与调用预演，不得调用其他管理接口",
        )


class RoutePreviewPermissionAndToolTests(RoutePreviewTestBase):
    async def test_preview_route_declaration_action_mapping_and_role_matrix(self) -> None:
        action = perm.READ_TOOL_ACTIONS.get("preview_route")
        self.assertEqual(action, "config.read", "preview_route 与页面预演同挂 config.read")
        self.assertEqual(perm.tool_action("preview_route"), "config.read")
        self.assertEqual(
            perm.classify_route("POST", "/api/routes/preview"), ("action", "config.read")
        )
        self.assertIn("config.read", perm.ACTIONS)

        declarations = {item["name"]: item for item in chat_tools.READ_TOOLS}
        self.assertIn("preview_route", declarations, "READ_TOOLS 缺少 preview_route 声明")
        declaration = declarations["preview_route"]
        self.assertEqual(set(declaration["properties"]), {"model", "org_id", "entry_format", "key_id"})
        self.assertNotIn("key_allowed_models", declaration["properties"], "工具不接受调用方给密钥可用模型")
        self.assertEqual(declaration["required"], ["model"])
        self.assertEqual(
            declaration["properties"]["entry_format"].get("enum"),
            ["anthropic_messages", "openai_chat", "openai_responses"],
        )
        self.assertIn("preview_route", {item["name"] for item in chat_tools.DECLARATIONS})

        self.gateway.preview_handler = lambda body: (200, _preview_body())
        for role in INTERNAL_ROLES:
            self._use_role(role)
            names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            self.assertIn("preview_route", names, role)
            self.assertTrue(chat_routes._tool_allowed(role, "preview_route", {}), role)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, (role, info.text))
            self.assertIn("preview_route", info.json()["tools"], role)
            page = await self._page({"model": "m-alpha"})
            self.assertEqual(page.status_code, 200, (role, page.text))
            result = await self._tool({"model": "m-alpha"}, role=role)
            self.assertTrue(result.get("ok"), (role, result))

        for role in ("internal_member", "org_admin", "org_member", "machine"):
            names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            self.assertNotIn("preview_route", names, role)
            self.assertFalse(chat_routes._tool_allowed(role, "preview_route", {}), role)
            self.gateway.reset_calls()
            denied = await self._tool({"model": "m-alpha"}, role=role)
            self.assertFalse(denied.get("ok"), (role, denied))
            self.assertIn("权限", str(denied.get("error")), (role, denied))
            self.assertEqual(self.gateway.calls, [], (role, "越权不得触达网关"))

        # 无权限账号页面接口同样 403 config.read；有权限的只读角色可用。
        self._use_role("internal_member")
        denied_page = await self._page({"model": "m-alpha"})
        self.assertEqual(denied_page.status_code, 403, denied_page.text)
        self.assertEqual(denied_page.json().get("action"), "config.read")
        self._use_role("machine")
        machine_page = await self._page({"model": "m-alpha"})
        self.assertEqual(machine_page.status_code, 403, machine_page.text)
        self.assertEqual(machine_page.json().get("action"), "config.read")
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        org_page = await self._page({"model": "m-alpha"})
        self.assertEqual(org_page.status_code, 403, org_page.text)
        self.assertEqual(org_page.json().get("action"), "config.read")
        for role in ("internal_member", "machine"):
            self._use_role(role)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, role)
            self.assertEqual(info.json().get("action"), "chat.use", role)

    async def test_a2ui_blocks_summary_warning_table_and_row_limit(self) -> None:
        result = {
            "ok": True,
            "model": "m-alpha",
            "entry_format": "anthropic_messages",
            "selected_endpoint_id": "e-a",
            "reason": "selected",
            "reason_text": REASON_TEXT["selected"],
            "visible": True,
            "candidates": [
                {**_candidate("e-a", priority=20, selected=True), "blocked_reason_text": None},
                {
                    **_candidate(
                        "e-b",
                        native_format="openai_chat",
                        priority=10,
                        circuit_state="open",
                        blocked_reason="circuit_open",
                    ),
                    "blocked_reason_text": REASON_TEXT["circuit_open"],
                },
            ],
            "snapshot": EXPECTED_SNAPSHOT_SYNCED,
            "note": "基于网关已加载快照；只读，不发真实请求。",
        }
        blocks, diagnostics = chat_a2ui.blocks_for_tool("preview_route", result, "t0")
        self.assertEqual(diagnostics, [])
        texts = [block for block in blocks if block.get("component") == "Text"]
        tables = [block for block in blocks if block.get("component") == "Table"]
        self.assertTrue(texts, "预演摘要应是 Text")
        self.assertEqual(len(tables), 1, "预演候选应输出一张 Table")
        summary = "\n".join(str(block.get("text") or "") for block in texts)
        self.assertIn("e-a", summary)
        self.assertIn(REASON_TEXT["selected"], summary)
        warning = "以网关当前已加载快照为准，数据库有改动待重载"
        self.assertNotIn(warning, summary, "已同步时不得显示待重载警示")
        table = tables[0]
        self.assertEqual(
            table.get("columns"),
            ["接入点", "服务商", "协议", "优先级", "熔断", "结果/排除原因"],
        )
        self.assertEqual(
            table.get("rows"),
            [
                ["e-a", "p-a", "anthropic_messages", "20", "closed", "会命中"],
                ["e-b", "p-a", "openai_chat", "10", "open", REASON_TEXT["circuit_open"]],
            ],
        )

        # 待重载：出现固定警示语。
        pending_result = {
            **result,
            "snapshot": EXPECTED_SNAPSHOT_PENDING,
        }
        pending_blocks, pending_diag = chat_a2ui.blocks_for_tool(
            "preview_route", pending_result, "t1"
        )
        self.assertEqual(pending_diag, [])
        pending_text = "\n".join(
            str(block.get("text") or "")
            for block in pending_blocks
            if block.get("component") == "Text"
        )
        self.assertIn(warning, pending_text)

        # 未命中：摘要写「无」并带原因文案。
        missed = {
            **result,
            "selected_endpoint_id": None,
            "reason": "no_compatible_endpoint",
            "reason_text": REASON_TEXT["no_compatible_endpoint"],
            "candidates": [
                {
                    **_candidate(
                        "e-resp",
                        native_format="openai_responses",
                        blocked_reason="entry_format_mismatch",
                    ),
                    "blocked_reason_text": REASON_TEXT["entry_format_mismatch"],
                }
            ],
            "snapshot": None,
        }
        missed_blocks, _ = chat_a2ui.blocks_for_tool("preview_route", missed, "t2")
        missed_text = "\n".join(
            str(block.get("text") or "")
            for block in missed_blocks
            if block.get("component") == "Text"
        )
        self.assertIn("无", missed_text)
        self.assertIn(REASON_TEXT["no_compatible_endpoint"], missed_text)

        # 行数上限：候选超过 MAX_TABLE_ROWS 时，面板清洗后不超过上限。
        limit = chat_a2ui.MAX_TABLE_ROWS
        many = {
            **result,
            "candidates": [
                {**_candidate(str(index)), "blocked_reason_text": None}
                for index in range(limit + 5)
            ],
        }
        many_blocks, _ = chat_a2ui.blocks_for_tool("preview_route", many, "t3")
        kept, _ = chat_a2ui.sanitize_components(many_blocks)
        many_tables = [block for block in kept if block.get("component") == "Table"]
        self.assertEqual(len(many_tables), 1)
        self.assertEqual(len(many_tables[0]["rows"]), limit)

        # 失败沿用统一提醒。
        failed_blocks, failed_diag = chat_a2ui.blocks_for_tool(
            "preview_route", {"ok": False, "error": "网关不可达"}, "t4"
        )
        self.assertEqual(failed_diag, [])
        self.assertEqual(len(failed_blocks), 1)
        self.assertEqual(failed_blocks[0].get("tone"), "warn")
        self.assertIn("这项查不到", failed_blocks[0].get("text", ""))
        self.assertIn("网关不可达", failed_blocks[0].get("text", ""))

    async def test_chat_turn_log_records_preview_tool_call_redacted(self) -> None:
        # 历史守卫：对话轮次日志沿用 record_turn 脱敏记录 preview_route 的入参与结果。
        log_result = {
            "ok": True,
            "model": "m-alpha",
            "selected_endpoint_id": "e-a",
            "reason": "selected",
            "reason_text": REASON_TEXT["selected"],
            "visible": True,
            "candidates": [],
            "snapshot": EXPECTED_SNAPSHOT_SYNCED,
            "note": "基于网关已加载快照；只读，不发真实请求。",
            "debug": {
                "password": "sample-password-79",
                "authorization": "Bearer sample-bearer-value-79",
                "text": "密钥 " + "sk-" + "sampleKeyMaterial79",
            },
        }
        log_id = chat_logs.record_turn(
            self.admin,
            conversation_id="conv-79",
            account_id=self.root_id,
            role="platform_admin",
            user_message="预演 m-alpha 会不会走 e-a",
            answer="会命中 e-a",
            tool_calls=[
                {
                    "name": "preview_route",
                    "args": {"model": "m-alpha", "key_id": "k-preview"},
                    "ok": True,
                    "result": log_result,
                }
            ],
            diagnostics=[],
            model="deepseek-flash",
            status="ok",
            now_iso="2026-12-30T00:00:00Z",
        )
        self.assertIsInstance(log_id, int)
        turns = chat_logs.list_turns(self.admin, conversation_id="conv-79")
        self.assertEqual(len(turns), 1)
        turn = turns[0]
        self.assertEqual(turn["tool_calls"][0]["name"], "preview_route")
        self.assertEqual(turn["tool_calls"][0]["args"], {"model": "m-alpha", "key_id": "k-preview"})
        self.assertEqual(turn["tool_calls"][0]["result"]["reason"], "selected")
        blob = json.dumps(turn["tool_calls"], ensure_ascii=False)
        for secret in ("sample-password-79", "sample-bearer-value-79", "sk-" + "sampleKeyMaterial79"):
            self.assertNotIn(secret, blob)
        self.assertIn("[已脱敏]", blob)

    async def test_history_guard_page_preview_legacy_fields_and_payload_unchanged(self) -> None:
        self._use_role("platform_admin")
        raw = _preview_body()
        self.gateway.preview_handler = lambda body: (200, raw)
        self.gateway.reset_calls()
        response = await self._page({"model": "m-alpha", "org_id": "org-a", "entry_format": "openai_chat"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        for key in (
            "model",
            "entry_format",
            "mode",
            "selected_endpoint_id",
            "reason",
            "visible",
            "failover_enabled",
            "allow_cross_provider",
        ):
            self.assertEqual(data[key], raw[key], "既有预演字段被改写：" + key)
        self.assertEqual(len(data["candidates"]), len(raw["candidates"]))
        for item, raw_item in zip(data["candidates"], raw["candidates"]):
            for name, value in raw_item.items():
                self.assertEqual(item[name], value, "既有候选字段被改写：" + name)
        sent = self.gateway.preview_calls[-1]
        self.assertEqual(sent["model"], "m-alpha")
        self.assertEqual(sent["org_id"], "org-a")
        self.assertEqual(sent["entry_format"], "openai_chat")

        self.gateway.reset_calls()
        missing = await self._page({})
        self.assertEqual(missing.status_code, 422)
        self.assertEqual(
            missing.json(), {"error": "invalid_parameters", "detail": "model 必填"}
        )
        bad_format = await self._page({"model": "m-alpha", "entry_format": "bad"})
        self.assertEqual(bad_format.status_code, 422)
        self.assertEqual(bad_format.json(), {"error": "invalid_entry_format"})
        self.assertEqual(self.gateway.preview_calls, [])

    async def test_history_guard_routes_for_model_declaration_mapping_and_return_unchanged(self) -> None:
        declarations = {item["name"]: item for item in chat_tools.READ_TOOLS}
        self.assertIn("routes_for_model", declarations)
        declaration = declarations["routes_for_model"]
        self.assertEqual(set(declaration["properties"]), {"model"})
        self.assertEqual(declaration["required"], [])
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("routes_for_model"), "config.read")
        self.assertEqual(perm.tool_action("routes_for_model"), "config.read")

        self.gateway.reset_calls()
        result = await asyncio.to_thread(
            chat_routes.run_tool, "routes_for_model", {"model": "m-alpha"}, "platform_admin"
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["loaded_at"], "2026-12-30T00:00:00Z")
        self.assertEqual(result["content_hash"], "hash-SENTINEL-79")
        self.assertEqual(
            result["groups"],
            [
                {
                    "model": "m-alpha",
                    "endpoints": [
                        {
                            "id": "e-a",
                            "provider_id": "p-a",
                            "upstream_model": "e-a-upstream",
                            "priority": 20,
                            "native_format": "anthropic_messages",
                        }
                    ],
                }
            ],
        )
        self.assertEqual(
            [(item["method"], item["path"]) for item in self.gateway.calls],
            [("GET", "/admin/routes")],
            "routes_for_model 仍只查 /admin/routes，不调快照或预演",
        )
        missing = await asyncio.to_thread(
            chat_routes.run_tool, "routes_for_model", {"model": "no-such-model"}, "platform_admin"
        )
        self.assertFalse(missing.get("ok"))
        self.assertIn("还没加载", missing["error"])


if __name__ == "__main__":
    unittest.main()
