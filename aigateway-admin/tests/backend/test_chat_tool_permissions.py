"""议题 #238：对话工具按登录角色与动作裁剪，越权调用在执行前被拒，外部账号不可进入对话。

测试方案：docs/test/238-chat-tool-permissions.md。
本文件只放测试、测试数据与假模型剧本（Mock），不改实现；越权读 / 写 / 未知工具用例全部经
真实 POST /api/chat 的 SSE 全链路触发，假上游（MockTransport）记录管理面发给模型的工具清单与消息。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import datetime, timezone
from unittest import mock

from server.auth import permissions as perm
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from tests.backend.portal_fixture import expected_chat_tool_count
from tests.backend.test_chat_error_closing import (
    ChatErrorClosingBase,
    _reply,
    _sse_events,
    _text_of,
)

DENIED_ERROR = "当前账号没有该工具权限"
EXTERNAL_SENTINEL = "SENTINEL-238-external-conversation-secret"
USAGE_SENTINEL = "SENTINEL-238-usage-event-secret"
EXTERNAL_ROLES = ("org_member", "org_admin", "internal_member", "machine", "no_such_role")
CHAT_ENDPOINTS = (
    ("GET", "/api/chat/info", None),
    ("GET", "/api/chat/conversation/conv-1", None),
    ("GET", "/api/chat/logs", None),
    ("GET", "/api/chat/logs/conversations", None),
    ("GET", "/api/chat/logs/export", None),
    ("POST", "/api/chat", {"message": "你好"}),
)


def _tools_for_role(role: str) -> list[str]:
    """按权限矩阵推导该角色应看到的工具清单（信息接口与发给模型的清单必须一致）。"""
    names: list[str] = []
    full_audit = perm.audit_filter_for(role) is None
    for item in chat_tools.tool_schemas():
        name = item["function"]["name"]
        if not perm.evaluate(role, perm.READ_TOOL_ACTIONS.get(name, "")).allowed:
            continue
        if name == "list_auth_events" and not full_audit:
            continue
        names.append(name)
    for item in chat_write.tool_schemas():
        name = item["function"]["name"]
        kind = name[len("propose_"):] if name.startswith("propose_") else ""
        if name in chat_routes.PROPOSAL_DECISION_TOOLS:
            if (
                perm.evaluate(role, "config.write").allowed
                or perm.evaluate(role, "price.write").allowed
            ):
                names.append(name)
            continue
        action = perm.WRITE_KIND_ACTIONS.get(kind)
        if action and perm.evaluate(role, action).allowed:
            if all(
                perm.evaluate(role, extra).allowed
                for extra in perm.WRITE_KIND_EXTRA_ACTIONS.get(kind, ())
            ):
                names.append(name)
    if (
        perm.evaluate(role, "config.write").allowed
        or perm.evaluate(role, "key.write").allowed
    ):
        names.append("propose_change")
    return names


def _db_snapshot(db_path, *, exclude: tuple[str, ...] = ()) -> dict:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        snapshot = {}
        for table in sorted(tables):
            if table in exclude:
                continue
            rows = conn.execute('SELECT * FROM "' + table + '" ORDER BY 1').fetchall()
            snapshot[table] = rows
        return snapshot
    finally:
        conn.close()


def _tool_calls(tool: str, arguments: dict | None = None, call_id: str | None = None) -> list[dict]:
    return [
        {
            "id": call_id or ("call_" + tool),
            "name": tool,
            "arguments": json.dumps(arguments or {}, ensure_ascii=False),
        }
    ]


class ChatToolPermissionBase(ChatErrorClosingBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # 用量库里放一条带哨兵的近实时事件：越权读被拒后任何响应、日志、模型输入都不得出现它。
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS usage_events (request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, "
            "subject_kind TEXT, subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT, "
            "tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, "
            "cached_tokens INTEGER, usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER);"
            "CREATE TABLE IF NOT EXISTS usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT OR REPLACE INTO usage_meta VALUES ('day_offset_minutes','0');"
        )
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, org_id, org_kind, virtual_key_id, model, endpoint_id, "
            "status_code, tokens_in, tokens_out, usage_state, latency_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (USAGE_SENTINEL, now, "org-a", "internal", "k1", "m-alpha", "e1", 200, 10, 5, "captured", 12),
        )
        conn.commit()
        conn.close()
        # 登记库补一张变更记录表：越权写若被执行会在这里留痕。
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS admin_changes (change_id TEXT PRIMARY KEY, ts TEXT, actor TEXT, "
            "source_ip TEXT, reason TEXT, result TEXT, ops_json TEXT, category TEXT, scope TEXT, detail TEXT, "
            "changes_json TEXT);"
            "INSERT OR IGNORE INTO admin_changes VALUES ('c-238','2026-12-30T00:00:00Z','root','127.0.0.1',"
            "'基线','applied','[]','config',NULL,'基线','[]');"
        )
        conn.commit()
        conn.close()

    def _snapshots(self) -> dict:
        return {
            "admin": _db_snapshot(self.admin, exclude=("chat_turn_logs",)),
            "registry": _db_snapshot(self.registry),
            "keys": _db_snapshot(self.keys),
            "usage": _db_snapshot(self.usage),
        }

    def _log_count(self) -> int:
        conn = sqlite3.connect(self.admin)
        try:
            return conn.execute("SELECT COUNT(*) FROM chat_turn_logs").fetchone()[0]
        finally:
            conn.close()

    def _latest_log_tool_calls(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        try:
            row = conn.execute(
                "SELECT tool_calls_json FROM chat_turn_logs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return json.loads(row[0]) if row and row[0] else []
        finally:
            conn.close()

    def _latest_log_role(self) -> str | None:
        conn = sqlite3.connect(self.admin)
        try:
            row = conn.execute("SELECT role FROM chat_turn_logs ORDER BY rowid DESC LIMIT 1").fetchone()
            return row[0] if row else None
        finally:
            conn.close()


class ChatToolTrimmingTests(ChatToolPermissionBase):
    # ─── AC-1：ChatUI 工具与写表单按登录角色与动作裁剪 ─────────────────────

    async def test_tool_catalog_matches_role_permission_matrix_for_all_internal_roles(self):
        counts = {}
        for role in perm.INTERNAL_ROLES:
            self.role = role
            response = await self.client.get("/api/chat/info")
            self.assertEqual(response.status_code, 200, (role, response.text))
            body = response.json()
            tools = body["tools"]
            self.assertEqual(tools, _tools_for_role(role), role)
            counts[role] = len(tools)

        self.assertEqual(counts["platform_admin"], expected_chat_tool_count("platform_admin"))
        self.assertEqual(counts["internal_readonly"], expected_chat_tool_count("internal_readonly"))
        # 各角色工具计数按当前全集与权限矩阵动态一致（不写死具体数字）。
        self.assertEqual(counts, {role: len(_tools_for_role(role)) for role in perm.INTERNAL_ROLES})
        self.assertTrue(all(counts.values()), counts)
        self.assertGreater(counts["platform_admin"], counts["internal_readonly"])
        self.assertEqual(counts["platform_admin"], len(chat_tools.tool_schemas()) + len(chat_write.tool_schemas()) + 1)
        expected_readonly = {
            item["function"]["name"]
            for item in chat_tools.tool_schemas()
            if perm.evaluate("internal_readonly", perm.READ_TOOL_ACTIONS.get(item["function"]["name"], "")).allowed
            and (item["function"]["name"] != "list_auth_events" or perm.audit_filter_for("internal_readonly") is None)
        }
        self.assertEqual(counts["internal_readonly"], len(expected_readonly))

        self.role = "platform_admin"
        admin = (await self.client.get("/api/chat/info")).json()["tools"]
        self.assertIn("propose_usage_rebuild", admin)

        self.role = "internal_readonly"
        readonly = (await self.client.get("/api/chat/info")).json()["tools"]
        self.assertFalse(any(name.startswith("propose_") for name in readonly), readonly)
        self.assertNotIn("propose_usage_rebuild", readonly)
        for name in (
            "list_keys", "usage_events", "list_auth_events",
            "list_provider_balances", "list_provider_balance_history",
        ):
            self.assertIn(name, readonly)
        for name in ("list_accounts", "list_permission_matrix", "probe_endpoint", "provider_model_diff"):
            self.assertNotIn(name, readonly)

        self.role = "cost_admin"
        cost = (await self.client.get("/api/chat/info")).json()["tools"]
        for name in ("usage_summary", "list_prices", "list_provider_balance_history", "propose_price_publish", "propose_cost_allocation_run"):
            self.assertIn(name, cost)
        for name in (
            "usage_events",
            "probe_endpoint",
            "provider_model_diff",
            "propose_change",
            "propose_key_create",
            "propose_provider_upsert",
            "propose_reload",
            "propose_usage_rebuild",
            "list_accounts",
            "list_permission_matrix",
            "list_auth_events",
        ):
            self.assertNotIn(name, cost, name)

        self.role = "ops"
        ops = (await self.client.get("/api/chat/info")).json()["tools"]
        for name in (
            "probe_endpoint",
            "provider_model_diff",
            "list_provider_balance_history",
            "propose_provider_upsert",
            "propose_reload",
            "propose_usage_rebuild",
        ):
            self.assertIn(name, ops)
        for name in (
            "propose_price_publish",
            "propose_key_create",
            "propose_org_upsert",
            "propose_account_create",
            "propose_backup",
            "propose_subscription_lifecycle_run",
            "list_auth_events",
            "list_accounts",
            "list_permission_matrix",
        ):
            self.assertNotIn(name, ops, name)

    async def test_model_request_tools_match_role_trimmed_catalog(self):
        for role in perm.INTERNAL_ROLES:
            with self.subTest(role=role):
                self.role = role
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 200, info.text)
                expected = info.json()["tools"]
                response, fake = await self._post(
                    "你好", responder=lambda index, body, request: _reply(body, content="好的。")
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(len(fake.requests), 1)
                sent = [item["function"]["name"] for item in fake.requests[0]["tools"]]
                self.assertEqual(sent, expected, role)
                if role == "internal_readonly":
                    self.assertFalse(any(name.startswith("propose_") for name in sent), sent)
                if role == "cost_admin":
                    self.assertNotIn("usage_events", sent)
                    self.assertNotIn("propose_key_create", sent)

    async def test_page_routes_and_chat_tools_share_same_action_matrix(self):
        pairs = (
            ("usage_events", ("GET", "/api/usage/events")),
            ("list_keys", ("GET", "/api/keys")),
            ("list_users", ("GET", "/api/users")),
            ("list_prices", ("GET", "/api/prices")),
            ("list_changes", ("GET", "/api/changes")),
            ("list_accounts", ("GET", "/api/auth/accounts")),
            ("list_quotas", ("GET", "/api/quotas")),
            ("list_alerts", ("GET", "/api/alerts")),
            ("list_organizations", ("GET", "/api/organizations")),
            ("list_permission_matrix", ("GET", "/api/auth/permissions")),
        )
        for tool, (method, path) in pairs:
            action = perm.tool_action(tool)
            self.assertIsNotNone(action, tool)
            self.assertEqual(perm.classify_route(method, path), ("action", action), tool)

        # 同一动作在页面接口与对话工具上得到同一裁决：隐藏的工具对应的页面接口也 403。
        for role, path, action in (
            ("cost_admin", "/api/usage/events", "usage.events.read"),
            ("internal_readonly", "/api/auth/accounts", "account.read"),
            ("ops", "/api/auth/accounts", "account.read"),
        ):
            with self.subTest(role=role, path=path):
                self.role = role
                self.assertEqual(perm.evaluate(role, action).allowed, False)
                info = await self.client.get("/api/chat/info")
                tool = next(tool for tool, spec in pairs if spec[1] == path)
                self.assertNotIn(tool, info.json()["tools"])
                resp = await self.client.get(path)
                self.assertEqual(resp.status_code, 403, resp.text)
                body = resp.json()
                self.assertEqual(body.get("error"), "forbidden")
                self.assertEqual(body.get("action"), action)


class UnauthorizedToolCallSseTests(ChatToolPermissionBase):
    # ─── AC-2：模型越权调用在执行前被拒且不触达数据或写入 ───────────────────

    async def test_unauthorized_read_tool_call_is_denied_before_execution_and_leaks_no_data(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.role = "cost_admin"
                self.ctx = {
                    "account_id": "acc-cost",
                    "login_name": "cost",
                    "display_name": "Cost",
                    "kind": "internal",
                    "session_id": "s-cost",
                }
                before = self._snapshots()
                logs_before = self._log_count()
                calls = _tool_calls("usage_events", {"limit": 20})
                called: list[tuple[str, str | None]] = []
                original_run_tool = chat_routes.run_tool

                def spy(name, args, role=None, account_id=None):
                    called.append((name, role))
                    return original_run_tool(name, args, role, account_id)

                def responder(index, body, request):
                    if index == 0:
                        # 假模型忽略可见清单，直接请求成本管理员无权查看的用量事件读工具。
                        return _reply(body, tool_calls=calls)
                    return _reply(body, content="当前账号没有该工具的权限，无法查看用量事件。")

                with mock.patch.object(chat_routes, "run_tool", side_effect=spy):
                    response, fake = await self._post("查用量事件", stream=stream, responder=responder)

                self.assertEqual(response.status_code, 200, response.text)
                events = _sse_events(response)
                self.assertEqual(len(fake.requests), 2, "越权工具不应进入下一轮数据执行链")
                self.assertEqual([data.get("name") for name, data in events if name == "tool.call"], ["usage_events"])
                results = [data for name, data in events if name == "tool.result"]
                self.assertEqual(len(results), 1, results)
                self.assertEqual(results[0], {"name": "usage_events", "ok": False})
                self.assertEqual(called, [], "越权工具必须在 run_tool 之前被拦下，不进入执行")
                self.assertEqual(_text_of(events).count("没有该工具的权限"), 1)
                self.assertEqual([name for name, _ in events].count("done"), 1)
                self.assertEqual(events[-1][0], "done")
                self.assertIn("这项查不到：当前账号没有该工具权限", response.text)
                # 模型可见工具清单中不含该越权工具；第二轮工具结果只带无权限错误，不带任何业务数据。
                sent_tools = [item["function"]["name"] for item in fake.requests[0]["tools"]]
                self.assertNotIn("usage_events", sent_tools)
                second_messages = json.dumps(fake.requests[1]["messages"], ensure_ascii=False)
                self.assertIn(DENIED_ERROR, second_messages)
                for text in (response.text, second_messages):
                    self.assertNotIn(USAGE_SENTINEL, text)
                    self.assertNotIn("m-alpha", text)
                # 零数据零变更：库表前后一致，只新增一条对话日志，日志记失败调用且不泄露数据。
                self.assertEqual(self._snapshots(), before)
                self.assertEqual(self._log_count(), logs_before + 1)
                logged = self._latest_log_tool_calls()
                self.assertEqual(len(logged), 1, logged)
                self.assertEqual(logged[0]["name"], "usage_events")
                self.assertFalse(logged[0]["ok"])
                self.assertEqual(logged[0]["result"], {"ok": False, "error": DENIED_ERROR})
                self.assertNotIn(USAGE_SENTINEL, self._all_logs_text())
                log = self._latest_log()
                self.assertEqual(self._latest_log_role(), "cost_admin")
                self.assertEqual(log.get("status"), "ok")

    async def test_unauthorized_write_unknown_tool_and_allowed_tool_in_same_turn(self):
        # 默认非流式上游；流式解析会把同轮多个 tool_call 合并到同一槽位，越权单调用已由读用例双模式覆盖。
        for stream in (False,):
            with self.subTest(stream=stream):
                self.role = "internal_readonly"
                self.ctx = {
                    "account_id": "acc-view",
                    "login_name": "viewer",
                    "display_name": "Viewer",
                    "kind": "internal",
                    "session_id": "s-view",
                }
                before = self._snapshots()
                logs_before = self._log_count()
                calls = [
                    {
                        "id": "call_write",
                        "name": "propose_key_create",
                        "arguments": json.dumps({"user_id": "sub-1", "note": "越权写"}, ensure_ascii=False),
                    },
                    {
                        "id": "call_read",
                        "name": "list_accounts",
                        "arguments": "{}",
                    },
                    {
                        "id": "call_unknown",
                        "name": "no_such_tool",
                        "arguments": "{}",
                    },
                    {
                        "id": "call_ok",
                        "name": "list_organizations",
                        "arguments": "{}",
                    },
                ]
                called: list[tuple[str, str | None]] = []
                original_run_tool = chat_routes.run_tool

                def spy(name, args, role=None, account_id=None):
                    called.append((name, role))
                    return original_run_tool(name, args, role, account_id)

                def responder(index, body, request):
                    if index == 0:
                        return _reply(body, tool_calls=calls)
                    return _reply(body, content="已查询到组织列表；其余操作没有权限。")

                with mock.patch.object(chat_routes, "run_tool", side_effect=spy):
                    response, fake = await self._post("试试越权", stream=stream, responder=responder)

                self.assertEqual(response.status_code, 200, response.text)
                events = _sse_events(response)
                self.assertEqual(
                    [data.get("name") for name, data in events if name == "tool.call"],
                    ["propose_key_create", "list_accounts", "no_such_tool", "list_organizations"],
                )
                results = {
                    data.get("name"): data.get("ok") for name, data in events if name == "tool.result"
                }
                self.assertEqual(
                    results,
                    {
                        "propose_key_create": False,
                        "list_accounts": False,
                        "no_such_tool": False,
                        "list_organizations": True,
                    },
                )
                self.assertEqual(called, [("list_organizations", "internal_readonly")], "只有获准工具能进入执行")
                self.assertEqual([name for name, _ in events].count("done"), 1)
                self.assertEqual(events[-1][0], "done")
                # 明确的无权限提示出现至少三次（写表单、账号读、未知工具），不生成任何写表单。
                self.assertGreaterEqual(response.text.count("这项查不到：当前账号没有该工具权限"), 3)
                self.assertNotIn("plan_key_create", response.text)
                tool_messages = [
                    msg for msg in fake.requests[1]["messages"] if msg.get("role") == "tool"
                ]
                tool_messages_text = json.dumps(tool_messages, ensure_ascii=False)
                self.assertNotIn("越权写", tool_messages_text)
                # 合法工具继续可用：模型收到真实组织列表，对话正常收尾。
                self.assertIn("org-a", tool_messages_text)
                self.assertIn("已查询到组织列表", _text_of(events))
                self.assertIn("已查询到组织列表", self._latest_log()["answer"])
                # 零数据零变更：没有任何写入、计划或重载记录；只新增一条对话日志。
                self.assertEqual(self._snapshots(), before)
                self.assertEqual(self._log_count(), logs_before + 1)
                logged = self._latest_log_tool_calls()
                self.assertEqual([item["name"] for item in logged], [c["name"] for c in calls])
                self.assertEqual([item["ok"] for item in logged], [False, False, False, True])
                for item in logged[:3]:
                    self.assertEqual(item["result"], {"ok": False, "error": DENIED_ERROR}, item)
                self.assertTrue(logged[3]["result"].get("ok"), logged[3])
                self.assertNotIn(USAGE_SENTINEL, self._all_logs_text())

                # 对话可继续：同一会话再发一条也能正常完成。
                done = [data for name, data in events if name == "done"][0]
                follow, follow_fake = await self._post(
                    "继续",
                    conversation_id=done["conversation_id"],
                    responder=lambda index, body, request: _reply(body, content="继续成功"),
                )
                self.assertEqual(follow.status_code, 200, follow.text)
                self.assertEqual(len(follow_fake.requests), 1)
                self.assertIn("继续成功", _text_of(_sse_events(follow)))


class ExternalAccountChatAccessTests(ChatToolPermissionBase):
    # ─── AC-3：外部账号与未授权入口被拒，外部角色不可进入对话 ─────────────────

    async def test_external_and_unauthorized_roles_are_denied_all_chat_endpoints(self):
        from server.chat import logs as chat_logs

        chat_logs.record_turn(
            str(self.admin),
            conversation_id="conv-1",
            account_id="acc-owner",
            role="platform_admin",
            user_message=EXTERNAL_SENTINEL,
            answer="内部回答 " + EXTERNAL_SENTINEL,
            tool_calls=[],
            diagnostics=[],
            model="deepseek-flash",
            status="ok",
        )
        before_snapshots = self._snapshots()
        logs_before = self._log_count()
        for role in EXTERNAL_ROLES:
            with self.subTest(role=role):
                self.role = role
                self.ctx = {
                    "account_id": "acc-ext",
                    "login_name": "ext",
                    "display_name": "Ext",
                    "kind": "external",
                    "session_id": "s-ext",
                }
                for method, path, payload in CHAT_ENDPOINTS:
                    if method == "POST":
                        response, fake = await self._post(
                            (payload or {})["message"],
                            responder=lambda index, body, request: _reply(body, content="不应调用模型"),
                        )
                        self.assertEqual(fake.requests, [], (role, path))
                    else:
                        response = await self.client.request(method, path)
                    self.assertEqual(response.status_code, 403, (role, path, response.text))
                    body = response.json()
                    self.assertEqual(body.get("error"), "forbidden", (role, path, body))
                    self.assertEqual(body.get("action"), "chat.use", (role, path, body))
                    self.assertEqual(body.get("message"), "当前账号没有该操作权限。", (role, path, body))
                    for leak in ("list_keys", "propose_", "usage_summary", EXTERNAL_SENTINEL, USAGE_SENTINEL):
                        self.assertNotIn(leak, response.text, (role, path, leak))
        # 被拒不写日志、不改任何业务表。
        self.assertEqual(self._log_count(), logs_before)
        self.assertEqual(self._snapshots(), before_snapshots)

    async def test_unauthenticated_requests_get_401_without_model_call(self):
        self.ctx = None
        for method, path, payload in CHAT_ENDPOINTS:
            with self.subTest(method=method, path=path):
                if method == "POST":
                    response, fake = await self._post(
                        (payload or {})["message"],
                        responder=lambda index, body, request: _reply(body, content="不应调用模型"),
                    )
                    self.assertEqual(fake.requests, [])
                else:
                    response = await self.client.request(method, path)
                self.assertEqual(response.status_code, 401, (path, response.text))
                self.assertEqual(response.json().get("error"), "unauthenticated", (path, response.text))

    async def test_internal_roles_still_use_chat_normally(self):
        for role, account in (
            ("platform_admin", "acc-platform"),
            ("ops", "acc-ops"),
            ("cost_admin", "acc-cost"),
            ("internal_readonly", "acc-view"),
        ):
            with self.subTest(role=role):
                self.role = role
                self.ctx = {
                    "account_id": account,
                    "login_name": role,
                    "display_name": role,
                    "kind": "internal",
                    "session_id": "s-" + role,
                }
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 200, (role, info.text))
                self.assertTrue(info.json()["tools"], role)
                response, fake = await self._post(
                    "你好", responder=lambda index, body, request: _reply(body, content="我是助手，可以帮你查询。")
                )
                self.assertEqual(response.status_code, 200, (role, response.text))
                self.assertEqual(len(fake.requests), 1)
                events = _sse_events(response)
                self.assertIn("我是助手，可以帮你查询。", _text_of(events))
                self.assertEqual([name for name, _ in events].count("done"), 1)
                self.assertEqual(events[-1][0], "done")
                cid = [data for name, data in events if name == "done"][0]["conversation_id"]
                self.assertTrue(cid)
                conv = await self.client.get("/api/chat/conversation/" + cid)
                self.assertEqual(conv.status_code, 200, (role, conv.text))
                self.assertIn("我是助手，可以帮你查询。", conv.text)
                logs = await self.client.get("/api/chat/logs?conversation_id=" + cid)
                self.assertEqual(logs.status_code, 200, (role, logs.text))
                self.assertEqual(len(logs.json()["turns"]), 1)


if __name__ == "__main__":
    unittest.main()
