"""议题 #75：查看模型组实际选路顺序的双线验收测试（AC-1~AC-3）。

口径（Issue #75 正文与「不触发设计的小缺口」）：
- 页面「网关实际尝试顺序」与对话工具 `routes_for_model` 都只认网关已加载的 `/admin/routes` 快照；
  待重载时显示旧快照顺序并给出警示；重载后跟着更新。
- 未加载、全停用的模型组不显示为可路由；全停用模型组落到「还没加载」提示，不伪造顺序。
- 页面行里的优先级数字取登记库值、对话工具的 `provider_id` 字段当前为空，均按现状口径接受；
  AC-2 不要求接入方字段，测试不把两者当缺陷。
- 不可达、未配网关令牌、无权限（外部/机器角色与直接越权调用）明确降级且不泄露路由；恢复后正常返回。
- 与 #79 选路预演（`POST /api/routes/preview` -> `/admin/route-preview`）区分：本议题只读
  `/admin/routes`，不调用预演接口，返回也没有候选/原因字段。

不启动真实网关，用同一份有状态假网关分别驱动页面代理（`main._gateway_client`）与对话工具
（`server.chat.tools._gateway_json`），保证两侧看到同一份快照并能模拟待重载与重载恢复。
"""

from __future__ import annotations

import copy
import json
import unittest
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools

INTERNAL_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")
EXTERNAL_AND_MACHINE_ROLES = ("internal_member", "org_admin", "org_member", "machine")


def _group(model: str, endpoints: list[dict]) -> dict:
    return {"model": model, "endpoints": endpoints}


def _entry(item_id: str, priority: int, native_format: str, upstream_model: str) -> dict:
    # 与网关 `GET /admin/routes` 的真实字段一致：只有 provider（名称），没有 provider_id。
    return {
        "id": item_id,
        "priority": priority,
        "native_format": native_format,
        "upstream_model": upstream_model,
        "provider": "DeepSeek",
    }


class FakeGateway:
    """有状态的假网关：待重载时 loaded 不变，POST /admin/reload 后切到新快照。"""

    def __init__(self) -> None:
        self.loaded_at = "2026-12-30T10:00:00Z"
        self.loaded_hash = "loaded-hash-1"
        self.loaded_endpoint_count = 2
        self.db_endpoint_count = 5
        self.db_hash = "db-hash-2"
        self.in_sync = False
        self.changed_categories = ["endpoints", "routing"]
        self.mode = "ok"
        # 已加载快照：m-alpha 只有启用的 e1、e2；m-beta（全停用，e4）与 m-gamma（未加载，e5）都不在。
        self.groups = [
            _group(
                "m-alpha",
                [
                    _entry("e1", 20, "openai_chat", "alpha-up"),
                    _entry("e2", 10, "anthropic_messages", "alpha-up2"),
                ],
            )
        ]
        # 重载后的快照：库里 e2 优先级已改成 30；m-gamma 上线；全停用的 m-beta 仍然不加载。
        self.after_reload_groups = [
            _group(
                "m-alpha",
                [
                    _entry("e2", 30, "anthropic_messages", "alpha-up2"),
                    _entry("e1", 20, "openai_chat", "alpha-up"),
                ],
            ),
            _group("m-gamma", [_entry("e5", 5, "openai_chat", "gamma-up")]),
        ]
        self.calls: list[tuple[str, str]] = []

    def snapshot(self) -> dict:
        return {
            "registry_loaded": True,
            "endpoint_count": self.loaded_endpoint_count,
            "content_hash": self.loaded_hash,
            "loaded_at": self.loaded_at,
            "db_sampled_at": "2026-12-30T10:00:05Z",
            "db_endpoint_count": self.db_endpoint_count,
            "db_content_hash": self.db_hash,
            "in_sync": self.in_sync,
            "changed_categories": list(self.changed_categories),
            "db_error": None,
            "db_error_text": None,
        }

    def reload(self) -> None:
        self.groups = copy.deepcopy(self.after_reload_groups)
        self.loaded_at = "2026-12-30T10:05:00Z"
        self.loaded_hash = "loaded-hash-2"
        self.loaded_endpoint_count = 3
        self.in_sync = True
        self.changed_categories = []

    def call(self, method: str, path: str, query: dict[str, str]) -> tuple[int, dict]:
        if self.mode == "unreachable":
            raise httpx.ConnectError("connect failed")
        if self.mode == "auth_failed":
            return 401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid admin token"}}
        if method == "GET" and path == "/admin/snapshot":
            return 200, self.snapshot()
        if method == "GET" and path == "/admin/routes":
            wanted = query.get("model")
            groups = [copy.deepcopy(g) for g in self.groups if wanted is None or g["model"] == wanted]
            if wanted is not None and not groups:
                return 404, {"error": "group_not_found"}
            return 200, {
                "registry_loaded": True,
                "loaded_at": self.loaded_at,
                "content_hash": self.loaded_hash,
                "groups": groups,
            }
        if method == "POST" and path == "/admin/reload":
            self.reload()
            return 200, {
                "reloaded": True,
                "endpoint_count": self.loaded_endpoint_count,
                "group_count": len(self.groups),
            }
        if method == "POST" and path == "/admin/route-preview":
            return 200, {
                "ok": True,
                "endpoint_id": "e1",
                "reason": "highest_priority",
                "candidates": [{"id": "e1", "status": "candidate"}],
            }
        return 404, {"error": "not_found"}

    # 页面代理侧：httpx.AsyncClient(MockTransport) 的处理器
    def handle_async(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        status, body = self.call(request.method, request.url.path, dict(request.url.params))
        return httpx.Response(status, json=body)

    # 对话工具侧：等价于 server.chat.tools._gateway_json 的返回契约
    def gateway_json(self, method: str, path: str) -> tuple[object | None, str | None]:
        self.calls.append((method, path))
        try:
            status, body = self.call(method, path, {})
        except httpx.HTTPError:
            return None, "网关不可达"
        if status >= 400:
            return None, "网关返回 %d" % status
        return body, None


class RoutesOrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.gateway = FakeGateway()
        self.role = "platform_admin"
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s1",
            "must_change_password": False,
        }
        self.tool_gateway_patch = mock.patch.object(chat_tools, "_gateway_json", side_effect=self.gateway.gateway_json)
        self.patches = [
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
            mock.patch.object(main, "GATEWAY_BIN", ""),
            mock.patch.object(main, "REGISTRY_DB", ""),
            mock.patch.object(main, "KEYS_DB", ""),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(
                main,
                "_gateway_client",
                side_effect=lambda timeout=10.0: httpx.AsyncClient(
                    transport=httpx.MockTransport(self.gateway.handle_async)
                ),
            ),
            self.tool_gateway_patch,
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()

    @staticmethod
    def _ids(group: dict) -> list[str]:
        return [item["id"] for item in group["endpoints"]]

    async def test_ac1_pending_reload_keeps_loaded_order_and_reload_updates_with_recovery(self) -> None:
        with self.subTest("待重载：页面接口、快照与对话工具都按已加载旧快照"):
            status = await self.client.get("/api/gateway/status")
            self.assertEqual(status.status_code, 200, status.text)
            snapshot = status.json()
            self.assertFalse(snapshot["in_sync"])
            self.assertEqual(snapshot["endpoint_count"], 2)
            self.assertEqual(snapshot["db_endpoint_count"], 5)
            self.assertEqual(snapshot["changed_categories"], ["endpoints", "routing"])
            self.assertEqual(snapshot["content_hash"], "loaded-hash-1")

            page_routes = await self.client.get("/api/gateway/routes")
            self.assertEqual(page_routes.status_code, 200, page_routes.text)
            page_body = page_routes.json()
            self.assertEqual(page_body["content_hash"], snapshot["content_hash"])
            self.assertEqual(page_body["loaded_at"], snapshot["loaded_at"])
            self.assertEqual([g["model"] for g in page_body["groups"]], ["m-alpha"])
            self.assertEqual(self._ids(page_body["groups"][0]), ["e1", "e2"], "待重载时仍是已加载顺序")
            self.assertEqual([e["priority"] for e in page_body["groups"][0]["endpoints"]], [20, 10], "已加载优先级未跟着库变")

            filtered = await self.client.get("/api/gateway/routes", params={"model": "m-alpha"})
            self.assertEqual(filtered.status_code, 200, filtered.text)
            self.assertEqual(self._ids(filtered.json()["groups"][0]), ["e1", "e2"])
            unknown = await self.client.get("/api/gateway/routes", params={"model": "m-gamma"})
            self.assertEqual(unknown.status_code, 404, unknown.text)
            self.assertEqual(unknown.json(), {"error": "group_not_found"})
            invalid = await self.client.get("/api/gateway/routes", params={"model": "bad name"})
            self.assertEqual(invalid.status_code, 422, invalid.text)
            self.assertEqual(invalid.json(), {"error": "invalid_model"})

            tool_all = chat_tools.tool_routes_for_model({})
            self.assertTrue(tool_all["ok"], tool_all)
            self.assertEqual(set(tool_all), {"ok", "loaded_at", "content_hash", "groups"})
            self.assertEqual(tool_all["loaded_at"], page_body["loaded_at"])
            self.assertEqual(tool_all["content_hash"], page_body["content_hash"])
            self.assertEqual([g["model"] for g in tool_all["groups"]], ["m-alpha"])
            self.assertEqual([e["id"] for e in tool_all["groups"][0]["endpoints"]], ["e1", "e2"])
            self.assertEqual([e["priority"] for e in tool_all["groups"][0]["endpoints"]], [20, 10])

            tool_one = chat_tools.tool_routes_for_model({"model": "m-alpha"})
            self.assertTrue(tool_one["ok"], tool_one)
            self.assertEqual([e["id"] for e in tool_one["groups"][0]["endpoints"]], ["e1", "e2"])

            blocks, diag = chat_a2ui.blocks_for_tool("routes_for_model", tool_all, "p")
            self.assertEqual(diag, [])
            self.assertEqual(blocks[0]["title"], "m-alpha 的尝试顺序")
            self.assertEqual([row[1] for row in blocks[0]["rows"]], ["e1", "e2"])
            self.assertEqual([row[2] for row in blocks[0]["rows"]], ["20", "10"])

        with self.subTest("重载后：快照同步、顺序与优先级跟着更新（恢复证据）"):
            preview = await self.client.post(
                "/api/confirm/preview", json={"kind": "reload", "target": "gateway"}
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            confirm_token = preview.json().get("confirm_token")
            self.assertTrue(confirm_token, "重载前须先预览取得一次性确认令牌")
            reloaded = await self.client.post(
                "/api/gateway/reload", headers={"X-Confirm-Token": confirm_token}
            )
            self.assertEqual(reloaded.status_code, 200, reloaded.text)
            self.assertIn(("POST", "/admin/reload"), self.gateway.calls)

            status_after = (await self.client.get("/api/gateway/status")).json()
            self.assertTrue(status_after["in_sync"])
            self.assertEqual(status_after["endpoint_count"], 3)
            self.assertEqual(status_after["changed_categories"], [])
            self.assertEqual(status_after["content_hash"], "loaded-hash-2")

            page_after = (await self.client.get("/api/gateway/routes")).json()
            self.assertEqual([g["model"] for g in page_after["groups"]], ["m-alpha", "m-gamma"])
            self.assertEqual(self._ids(page_after["groups"][0]), ["e2", "e1"], "重载后按新快照顺序")
            self.assertEqual([e["priority"] for e in page_after["groups"][0]["endpoints"]], [30, 20])
            self.assertEqual(page_after["content_hash"], status_after["content_hash"])

            tool_after = chat_tools.tool_routes_for_model({"model": "m-alpha"})
            self.assertTrue(tool_after["ok"], tool_after)
            self.assertEqual([e["id"] for e in tool_after["groups"][0]["endpoints"]], ["e2", "e1"])
            self.assertEqual(tool_after["content_hash"], page_after["content_hash"])
            self.assertNotIn("loaded-hash-1", json.dumps(tool_after, ensure_ascii=False))

    async def test_ac1_all_disabled_and_unloaded_groups_are_not_routable(self) -> None:
        with self.subTest("未加载与全停用：页面接口与对话工具都不给出可路由顺序"):
            page_all = (await self.client.get("/api/gateway/routes")).json()
            self.assertEqual([g["model"] for g in page_all["groups"]], ["m-alpha"], "全停用 m-beta 与未加载 m-gamma 都不在选路表")
            self.assertNotIn("e4", json.dumps(page_all, ensure_ascii=False), "停用接入点不在已加载选路表")
            self.assertNotIn("m-beta", json.dumps(page_all, ensure_ascii=False))
            self.assertNotIn("m-gamma", json.dumps(page_all, ensure_ascii=False))

            for model in ("m-beta", "m-gamma"):
                response = await self.client.get("/api/gateway/routes", params={"model": model})
                self.assertEqual(response.status_code, 404, (model, response.text))
                self.assertEqual(response.json(), {"error": "group_not_found"})

            tool_all = chat_tools.tool_routes_for_model({})
            self.assertTrue(tool_all["ok"], tool_all)
            self.assertEqual([g["model"] for g in tool_all["groups"]], ["m-alpha"])
            self.assertNotIn("m-beta", json.dumps(tool_all, ensure_ascii=False))
            self.assertNotIn("m-gamma", json.dumps(tool_all, ensure_ascii=False))
            self.assertNotIn("e4", json.dumps(tool_all, ensure_ascii=False))

            for model in ("m-beta", "m-gamma"):
                missing = chat_tools.tool_routes_for_model({"model": model})
                self.assertFalse(missing["ok"], (model, missing))
                self.assertIn("还没加载", missing["error"])
                self.assertIn(model, missing["error"])
                self.assertNotIn("groups", missing)
                self.assertNotIn("e1", json.dumps(missing, ensure_ascii=False))
                self.assertNotIn("e5", json.dumps(missing, ensure_ascii=False))

        with self.subTest("重载后：未加载的 m-gamma 上线，全停用的 m-beta 仍不显示为可路由"):
            preview = await self.client.post(
                "/api/confirm/preview", json={"kind": "reload", "target": "gateway"}
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            confirm_token = preview.json().get("confirm_token")
            self.assertTrue(confirm_token, "重载前须先预览取得一次性确认令牌")
            reloaded = await self.client.post(
                "/api/gateway/reload", headers={"X-Confirm-Token": confirm_token}
            )
            self.assertEqual(reloaded.status_code, 200, reloaded.text)

            page_after = (await self.client.get("/api/gateway/routes")).json()
            self.assertEqual([g["model"] for g in page_after["groups"]], ["m-alpha", "m-gamma"])
            self.assertNotIn("m-beta", json.dumps(page_after, ensure_ascii=False))
            self.assertNotIn("e4", json.dumps(page_after, ensure_ascii=False))

            gamma = chat_tools.tool_routes_for_model({"model": "m-gamma"})
            self.assertTrue(gamma["ok"], gamma)
            self.assertEqual([e["id"] for e in gamma["groups"][0]["endpoints"]], ["e5"])

            beta = chat_tools.tool_routes_for_model({"model": "m-beta"})
            self.assertFalse(beta["ok"], beta)
            self.assertIn("还没加载", beta["error"])
            self.assertNotIn("groups", beta)
            beta_page = await self.client.get("/api/gateway/routes", params={"model": "m-beta"})
            self.assertEqual(beta_page.status_code, 404, beta_page.text)

    async def test_ac2_routes_for_model_matches_page_fields_read_only_and_provider_id_current_convention(self) -> None:
        page = (await self.client.get("/api/gateway/routes")).json()
        self.gateway.calls.clear()
        tool_all = chat_tools.tool_routes_for_model({})
        tool_one = chat_tools.tool_routes_for_model({"model": "m-alpha"})
        self.assertTrue(tool_all["ok"], tool_all)
        self.assertTrue(tool_one["ok"], tool_one)

        page_group = page["groups"][0]
        tool_group = tool_all["groups"][0]
        self.assertEqual(tool_group["model"], page_group["model"])
        self.assertEqual([e["id"] for e in tool_group["endpoints"]], [e["id"] for e in page_group["endpoints"]])
        for page_entry, tool_entry in zip(page_group["endpoints"], tool_group["endpoints"]):
            self.assertEqual(set(tool_entry), {"id", "provider_id", "upstream_model", "priority", "native_format"})
            self.assertEqual(tool_entry["id"], page_entry["id"])
            self.assertEqual(tool_entry["upstream_model"], page_entry["upstream_model"])
            self.assertEqual(tool_entry["priority"], page_entry["priority"])
            self.assertEqual(tool_entry["native_format"], page_entry["native_format"])
            # 现状口径：网关返回 provider 名称，工具字段映射到 provider_id 时取不到值为 None；
            # AC-2 不要求接入方字段，这里只确认不编造、不越界带出其他字段。
            self.assertEqual(page_entry["provider"], "DeepSeek")
            self.assertNotIn("provider_id", page_entry)
            self.assertIsNone(tool_entry["provider_id"], "接入方字段现状为空，不伪造")
            self.assertNotIn("provider", tool_entry)

        blocks, diag = chat_a2ui.blocks_for_tool("routes_for_model", tool_all, "p")
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["rows"], [
            ["1", "e1", "20", "openai_chat"],
            ["2", "e2", "10", "anthropic_messages"],
        ])

        self.assertEqual(self.gateway.calls, [("GET", "/admin/routes"), ("GET", "/admin/routes")])
        self.assertTrue(all(method == "GET" and path == "/admin/routes" for method, path in self.gateway.calls))
        paths = {path for _, path in self.gateway.calls}
        self.assertNotIn("/admin/reload", paths, "查询不得触发重载")
        self.assertNotIn("/admin/route-preview", paths, "已加载顺序查询不是选路预演")
        before = copy.deepcopy(self.gateway.groups)
        chat_tools.tool_routes_for_model({})
        self.assertEqual(self.gateway.groups, before, "只读查询不得改动快照")

    async def test_ac2_routes_order_is_distinct_from_issue79_route_preview(self) -> None:
        self.gateway.calls.clear()
        tool_result = chat_tools.tool_routes_for_model({"model": "m-alpha"})
        self.assertTrue(tool_result["ok"], tool_result)
        page_routes = (await self.client.get("/api/gateway/routes")).json()
        self.assertEqual(
            set(self.gateway.calls),
            {("GET", "/admin/routes")},
            "查看实际选路顺序只读 /admin/routes，不调用 #79 选路预演",
        )
        for result in (tool_result, page_routes):
            text = json.dumps(result, ensure_ascii=False)
            for preview_only in ("candidates", "reason", "endpoint_id", "route-preview"):
                self.assertNotIn(preview_only, text, "#75 结果不含选路预演字段：" + preview_only)

        self.gateway.calls.clear()
        preview = await self.client.post("/api/routes/preview", json={"model": "m-alpha"})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(
            self.gateway.calls,
            [("GET", "/admin/snapshot"), ("POST", "/admin/route-preview")],
            "#79 预演走独立接口：按 #79 设计先 GET /admin/snapshot 再 POST /admin/route-preview",
        )
        preview_body = preview.json()
        self.assertTrue(preview_body["ok"])
        self.assertEqual(preview_body["endpoint_id"], "e1")
        self.assertIn("candidates", preview_body)
        self.assertIn("reason", preview_body)

        self.gateway.calls.clear()
        again = chat_tools.tool_routes_for_model({})
        self.assertTrue(again["ok"], again)
        self.assertEqual(self.gateway.calls, [("GET", "/admin/routes")])
        self.assertNotIn("candidates", json.dumps(again, ensure_ascii=False))

    async def test_ac3_unreachable_and_missing_token_degrade_and_recover(self) -> None:
        with self.subTest("网关不可达：页面与对话明确报错，不伪造顺序"):
            self.gateway.mode = "unreachable"
            page = await self.client.get("/api/gateway/routes")
            self.assertEqual(page.status_code, 502, page.text)
            self.assertEqual(page.json(), {"error": "gateway_unreachable", "detail": "ConnectError"})
            page_model = await self.client.get("/api/gateway/routes", params={"model": "m-alpha"})
            self.assertEqual(page_model.status_code, 502, page_model.text)
            for text in (page.text, page_model.text):
                self.assertNotIn("m-alpha", text)
                self.assertNotIn("e1", text)

            tool_all = chat_tools.tool_routes_for_model({})
            tool_one = chat_tools.tool_routes_for_model({"model": "m-alpha"})
            self.assertEqual(tool_all, {"ok": False, "error": "网关不可达"})
            self.assertEqual(tool_one, {"ok": False, "error": "网关不可达"})
            for result in (tool_all, tool_one):
                text = json.dumps(result, ensure_ascii=False)
                self.assertNotIn("groups", result)
                self.assertNotIn("m-alpha", text)
                self.assertNotIn("e1", text)

        with self.subTest("网关管理令牌错误：明确降级且不泄露令牌"):
            self.gateway.mode = "auth_failed"
            page_auth = await self.client.get("/api/gateway/routes")
            self.assertEqual(page_auth.status_code, 503, page_auth.text)
            self.assertEqual(page_auth.json(), {"error": "gateway_auth_failed"})
            self.assertNotIn("invalid admin token", page_auth.text)
            self.assertNotIn("gw-admin-token", page_auth.text)
            tool_auth = chat_tools.tool_routes_for_model({})
            self.assertFalse(tool_auth["ok"])
            self.assertNotIn("groups", tool_auth)
            self.assertEqual(tool_auth["error"], "网关返回 401")

        with self.subTest("管理面未配网关令牌：页面与对话都明确报错"):
            self.gateway.mode = "ok"
            with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
                page_no_token = await self.client.get("/api/gateway/routes")
                self.assertEqual(page_no_token.status_code, 503, page_no_token.text)
                self.assertEqual(page_no_token.json(), {"error": "admin_token_not_configured"})
            # 用真实 _gateway_json 的令牌检查分支（不连网）：清掉假网关补丁后读取 main.GATEWAY_ADMIN_TOKEN。
            self.tool_gateway_patch.stop()
            try:
                with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
                    no_token = chat_tools.tool_routes_for_model({})
                    self.assertEqual(no_token, {"ok": False, "error": "管理面没有配网关管理令牌"})
            finally:
                self.tool_gateway_patch.start()

        with self.subTest("恢复：网关可用后页面与对话回到已加载顺序，重载后仍一致"):
            self.gateway.mode = "ok"
            page_ok = await self.client.get("/api/gateway/routes")
            self.assertEqual(page_ok.status_code, 200, page_ok.text)
            self.assertEqual(self._ids(page_ok.json()["groups"][0]), ["e1", "e2"])
            tool_ok = chat_tools.tool_routes_for_model({"model": "m-alpha"})
            self.assertTrue(tool_ok["ok"], tool_ok)
            self.assertEqual([e["id"] for e in tool_ok["groups"][0]["endpoints"]], ["e1", "e2"])
            status_ok = await self.client.get("/api/gateway/status")
            self.assertEqual(status_ok.status_code, 200, status_ok.text)
            self.assertFalse(status_ok.json()["in_sync"])

    async def test_ac3_external_roles_and_direct_tool_calls_denied_without_route_leak(self) -> None:
        self.assertEqual(perm.classify_route("GET", "/api/gateway/routes"), ("action", "config.read"))
        self.assertEqual(perm.READ_TOOL_ACTIONS["routes_for_model"], "config.read")

        self.gateway.calls.clear()
        for role in EXTERNAL_AND_MACHINE_ROLES:
            self.role = role
            with self.subTest(role=role):
                self.assertFalse(perm.evaluate(role, "config.read").allowed)
                denied = await self.client.get("/api/gateway/routes")
                self.assertEqual(denied.status_code, 403, denied.text)
                body = denied.json()
                self.assertEqual(body["error"], "forbidden")
                self.assertEqual(body["action"], "config.read")
                text = denied.text
                for leaked in ("m-alpha", "e1", "e2", "groups", "loaded_at", "content_hash"):
                    self.assertNotIn(leaked, text, "无权限响应不得泄露路由：" + leaked)
                denied_model = await self.client.get("/api/gateway/routes", params={"model": "m-alpha"})
                self.assertEqual(denied_model.status_code, 403, denied_model.text)
                self.assertNotIn("m-alpha", denied_model.text)

                tool_denied = chat_routes.run_tool("routes_for_model", {}, role=role)
                self.assertFalse(tool_denied["ok"], (role, tool_denied))
                self.assertIn("权限", tool_denied["error"])
                self.assertNotIn("groups", tool_denied)
                self.assertEqual(self.gateway.calls, [], "无权限时不得调用网关")

        for role in INTERNAL_ROLES:
            self.role = role
            with self.subTest(role=role):
                self.assertTrue(perm.evaluate(role, "config.read").allowed)
                allowed = await self.client.get("/api/gateway/routes")
                self.assertEqual(allowed.status_code, 200, (role, allowed.text))
                self.assertEqual(self._ids(allowed.json()["groups"][0]), ["e1", "e2"])
                tool_allowed = chat_routes.run_tool("routes_for_model", {}, role=role)
                self.assertTrue(tool_allowed["ok"], (role, tool_allowed))
                self.assertEqual([e["id"] for e in tool_allowed["groups"][0]["endpoints"]], ["e1", "e2"])
        self.assertTrue(all(method == "GET" and path == "/admin/routes" for method, path in self.gateway.calls))


if __name__ == "__main__":
    unittest.main()
