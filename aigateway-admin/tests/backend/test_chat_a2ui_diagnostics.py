"""#228 对话结果截断提示与 A2UI 诊断可追：路由链路诊断、截断后下发与守卫。

覆盖：
- POST /api/chat 真实路由链路：工具结果的组件清洗诊断进入 done.diagnostics 与对话日志；
- 下发的 createSurface/updateComponents/updateDataModel 只带截断后的 rows/series 与 truncated 标记；
- 未知组件、越界属性与缺 id 仍被丢弃且不渲染；诊断只含结构标识与计数，不含单元格值等敏感原始数据；
- 目录/白名单/上限、50/12 边界、日志脱敏与账号可见性的既有守卫。
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes

SENTINEL_SECRET = "sk-sentinel-1234567890abcdef"
SENTINEL_CELL = "CELL-SENTINEL-2f9c"


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event = ""
        data: list[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data.append(line[len("data: "):])
        if event:
            events.append((event, json.loads("\n".join(data) or "{}")))
    return events


def a2ui_components(events: list[tuple[str, dict]]) -> tuple[list[dict], dict]:
    components: list[dict] = []
    data_blocks: dict = {}
    for event, payload in events:
        if event != "a2ui":
            continue
        if "createSurface" in payload:
            components.extend(payload["createSurface"].get("components") or [])
        elif "updateComponents" in payload:
            components.extend(payload["updateComponents"].get("components") or [])
        elif "updateDataModel" in payload:
            blocks = ((payload["updateDataModel"].get("value") or {}).get("blocks") or {})
            if isinstance(blocks, dict):
                data_blocks.update(blocks)
    return components, data_blocks


def a2ui_payload_text(events: list[tuple[str, dict]]) -> str:
    return json.dumps(
        [payload for event, payload in events if event == "a2ui"],
        ensure_ascii=False,
    )


def _fake_ask_model(tool_calls: list[dict]):
    rounds = {"count": 0}

    async def ask(messages, allow_tools=True, role=None):
        if rounds["count"] == 0 and tool_calls:
            rounds["count"] += 1
            yield "tool_calls", tool_calls
            yield "done", None
            return
        rounds["count"] += 1
        yield "text", "查询完成"
        yield "done", None

    return ask


class ChatA2uiRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        AuthStore(self.admin).initialize()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s1",
        }
        self.role = "platform_admin"
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
        ]
        for patch in self.patches:
            patch.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in reversed(self.patches):
            patch.stop()
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        self.tmp.cleanup()

    async def _chat(self, tool_calls: list[dict], *, run_tool=None, blocks_for_tool=None):
        patches = [mock.patch.object(chat_routes, "_ask_model", _fake_ask_model(tool_calls))]
        if run_tool is not None:
            patches.append(mock.patch.object(chat_routes, "run_tool", side_effect=run_tool))
        if blocks_for_tool is not None:
            patches.append(
                mock.patch.object(chat_routes.chat_a2ui, "blocks_for_tool", side_effect=blocks_for_tool)
            )
        for patch in patches:
            patch.start()
        try:
            response = await self.client.post("/api/chat", json={"message": "查一下"})
        finally:
            for patch in reversed(patches):
                patch.stop()
        self.assertEqual(response.status_code, 200, response.text)
        events = parse_sse(response.text)
        done = [payload for event, payload in events if event == "done"]
        self.assertTrue(done, "缺少 done 事件：%s" % response.text[:400])
        return events, done[-1]

    async def test_chat_route_sends_only_truncated_table_and_chart_and_reports_diagnostics(self):
        def fake_run(name, args, role=None, account_id=None):
            if name == "list_keys":
                return {
                    "ok": True,
                    "keys": [
                        {
                            "id": "k%d" % index,
                            "key_prefix": "row-%02d" % index,
                            "subject_id": "sub-1",
                            "org_id": "org-a",
                            "status_text": "启用中",
                        }
                        for index in range(63)
                    ],
                }
            if name == "usage_summary":
                return {
                    "ok": True,
                    "window_days": 1,
                    "timezone_label": "UTC",
                    "buckets": [
                        {"label": "s%02d" % index, "calls": index + 1, "tokens_in": 1, "tokens_out": 1}
                        for index in range(13)
                    ],
                }
            return {"ok": False, "error": "unexpected tool " + name}

        tool_calls = [
            {"id": "call_1", "name": "list_keys", "arguments": "{}"},
            {"id": "call_2", "name": "usage_summary", "arguments": "{}"},
        ]
        events, done = await self._chat(tool_calls, run_tool=fake_run)
        components, data_blocks = a2ui_components(events)
        by_id = {item.get("id"): item for item in components}

        table = by_id.get("t0-keys")
        self.assertIsNotNone(table, "缺少表格组件 t0-keys：%s" % sorted(by_id))
        # #247（C-1/C-12）：备注列为末列，默认归属列在其前。
        self.assertEqual(table.get("columns", [])[-2], "默认归属", "对话密钥表「默认归属」列在备注之前")
        self.assertEqual(table.get("columns", [])[-1], "备注", "对话密钥表末列为「备注」")
        self.assertTrue(
            all(row[-2] == "—" for row in table.get("rows") or []),
            "假数据缺默认归属字段时该列显示「—」",
        )
        self.assertTrue(
            all(row[-1] == "—" for row in table.get("rows") or []),
            "假数据缺备注字段时备注列显示「—」",
        )
        self.assertEqual(len(table.get("rows") or []), 50, "表格只应下发前 50 行")
        self.assertIs(table.get("truncated"), True, "表格必须带 truncated=true")
        self.assertNotIn("row-50", a2ui_payload_text(events), "下发浏览器的事件不得包含第 51 行")
        self.assertNotIn("row-51", a2ui_payload_text(events), "下发浏览器的事件不得包含第 52 行")
        logged_table = (data_blocks.get("t0-keys") or {})
        self.assertEqual(len(logged_table.get("rows") or []), 50, "dataModel 表格不得携带截断前全量行")
        self.assertIs(logged_table.get("truncated"), True)

        chart = by_id.get("t1-chart")
        self.assertIsNotNone(chart, "缺少条形图组件 t1-chart：%s" % sorted(by_id))
        self.assertEqual(len(chart.get("series") or []), 12, "条形图只应下发前 12 个系列")
        self.assertIs(chart.get("truncated"), True, "条形图必须带 truncated=true")
        logged_chart = (data_blocks.get("t1-chart") or {})
        self.assertEqual(len(logged_chart.get("series") or []), 12, "dataModel 条形图不得携带截断前全量系列")
        self.assertIs(logged_chart.get("truncated"), True)
        self.assertNotIn(
            "s12",
            json.dumps(chart, ensure_ascii=False) + json.dumps(logged_chart, ensure_ascii=False),
            "条形图组件与 dataModel 不得包含第 13 个系列",
        )

        diagnostics = done.get("diagnostics") or []
        self.assertIsInstance(diagnostics, list)
        table_diag = [item for item in diagnostics if "t0-keys" in item and "已截断" in item]
        self.assertEqual(len(table_diag), 1, "本轮诊断缺表格截断诊断：%r" % diagnostics)
        self.assertIn("63", table_diag[0], "表格截断诊断需带原始行数")
        self.assertIn("50", table_diag[0], "表格截断诊断需带上限行数")
        chart_diag = [item for item in diagnostics if "t1-chart" in item and "已截断" in item]
        self.assertEqual(len(chart_diag), 1, "本轮诊断缺条形图截断诊断：%r" % diagnostics)
        self.assertIn("13", chart_diag[0], "条形图截断诊断需带原始系列数")
        self.assertIn("12", chart_diag[0], "条形图截断诊断需带上限系列数")

        conversation_id = done.get("conversation_id") or ""
        self.assertTrue(conversation_id)
        logs_resp = await self.client.get("/api/chat/logs", params={"conversation_id": conversation_id})
        self.assertEqual(logs_resp.status_code, 200, logs_resp.text)
        turns = logs_resp.json()["turns"]
        self.assertEqual(len(turns), 1, logs_resp.text)
        logged_diag = turns[0]["diagnostics"]
        for item in diagnostics:
            self.assertIn(item, logged_diag, "日志诊断缺少本轮诊断条目：%r" % item)

    async def test_chat_route_sanitize_diagnostics_reach_done_and_log_without_sensitive_values(self):
        raw_blocks = [
            {"id": "t0-x", "component": "Script", "code": SENTINEL_SECRET},
            {
                "id": "t0-keys",
                "component": "Table",
                "title": "虚拟密钥",
                "columns": ["密钥"],
                "rows": [[SENTINEL_CELL + "-" + SENTINEL_SECRET]],
                "onClick": "alert(document.cookie)",
            },
            {
                "id": "t0-chart",
                "component": "BarChart",
                "title": "图表",
                "series": [{"label": "b%02d" % index, "value": index} for index in range(13)],
                "badProp": SENTINEL_SECRET,
            },
        ]

        def fake_run(name, args, role=None, account_id=None):
            return {"ok": True, "keys": []}

        def fake_blocks(name, result, prefix):
            return raw_blocks, []

        tool_calls = [{"id": "call_1", "name": "list_keys", "arguments": "{}"}]
        events, done = await self._chat(
            tool_calls, run_tool=fake_run, blocks_for_tool=fake_blocks
        )
        components, data_blocks = a2ui_components(events)
        by_id = {item.get("id"): item for item in components}
        self.assertFalse(
            [item for item in components if item.get("component") == "Script"],
            "未知组件不得进入下发的组件列表",
        )
        self.assertNotIn("t0-x", by_id, "未知组件不得进入下发的组件列表")
        for component in components:
            self.assertNotIn("onClick", component, "越界属性不得下发")
            self.assertNotIn("badProp", component, "越界属性不得下发")
        self.assertNotIn("Script", json.dumps(list(data_blocks.values()), ensure_ascii=False))
        self.assertNotIn("onClick", json.dumps(list(data_blocks.values()), ensure_ascii=False))
        self.assertNotIn("badProp", json.dumps(list(data_blocks.values()), ensure_ascii=False))
        self.assertEqual(len(by_id["t0-keys"]["rows"]), 1)
        self.assertEqual(len(by_id["t0-chart"]["series"]), 12)
        self.assertIs(by_id["t0-chart"].get("truncated"), True)
        self.assertNotIn("b12", json.dumps(by_id["t0-chart"], ensure_ascii=False))

        diagnostics = done.get("diagnostics") or []
        self.assertTrue(
            any("Script" in item and "不在目录" in item for item in diagnostics),
            "未知组件诊断缺失：%r" % diagnostics,
        )
        self.assertTrue(
            any("t0-keys" in item and "onClick" in item and "不在目录属性表里" in item for item in diagnostics),
            "越界属性诊断缺失：%r" % diagnostics,
        )
        self.assertTrue(
            any("t0-chart" in item and "badProp" in item and "不在目录属性表里" in item for item in diagnostics),
            "越界属性诊断缺失：%r" % diagnostics,
        )
        self.assertTrue(
            any("t0-chart" in item and "已截断" in item and "13" in item and "12" in item for item in diagnostics),
            "截断诊断缺失：%r" % diagnostics,
        )
        joined = "\n".join(diagnostics)
        for forbidden in (SENTINEL_SECRET, SENTINEL_CELL, "alert(document.cookie)", "client"):
            self.assertNotIn(forbidden, joined, "诊断不得回显单元格值或属性值")

        conversation_id = done.get("conversation_id") or ""
        self.assertTrue(conversation_id)
        logs_resp = await self.client.get("/api/chat/logs", params={"conversation_id": conversation_id})
        self.assertEqual(logs_resp.status_code, 200, logs_resp.text)
        turns = logs_resp.json()["turns"]
        self.assertEqual(len(turns), 1, logs_resp.text)
        logged_diag = turns[0]["diagnostics"]
        for item in diagnostics:
            self.assertIn(item, logged_diag, "日志诊断缺少本轮诊断条目：%r" % item)
        logged_joined = json.dumps(logged_diag, ensure_ascii=False)
        for forbidden in (SENTINEL_SECRET, SENTINEL_CELL, "alert(document.cookie)", "client", "[已脱敏]"):
            self.assertNotIn(forbidden, logged_joined, "日志诊断不得含敏感值占位符或原值")

    async def test_chat_route_exact_limits_and_small_results_show_no_truncation(self):
        def fake_run(name, args, role=None, account_id=None):
            if name == "list_keys":
                return {
                    "ok": True,
                    "keys": [
                        {"id": "k%d" % index, "key_prefix": "row-%02d" % index}
                        for index in range(50)
                    ],
                }
            if name == "usage_summary":
                return {
                    "ok": True,
                    "window_days": 1,
                    "timezone_label": "UTC",
                    "buckets": [
                        {"label": "s%02d" % index, "calls": 1, "tokens_in": 1, "tokens_out": 1}
                        for index in range(12)
                    ],
                }
            return {"ok": False, "error": "unexpected tool " + name}

        tool_calls = [
            {"id": "call_1", "name": "list_keys", "arguments": "{}"},
            {"id": "call_2", "name": "usage_summary", "arguments": "{}"},
        ]
        events, done = await self._chat(tool_calls, run_tool=fake_run)
        components, data_blocks = a2ui_components(events)
        by_id = {item.get("id"): item for item in components}
        self.assertEqual(len(by_id["t0-keys"]["rows"]), 50)
        # #247（C-1/C-12）：备注列为末列，默认归属列在其前；缺备注/默认归属字段均显示「—」。
        self.assertEqual(by_id["t0-keys"]["columns"][-2], "默认归属")
        self.assertEqual(by_id["t0-keys"]["columns"][-1], "备注")
        self.assertTrue(all(row[-2] == "—" for row in by_id["t0-keys"]["rows"]))
        self.assertTrue(all(row[-1] == "—" for row in by_id["t0-keys"]["rows"]))
        self.assertFalse(by_id["t0-keys"].get("truncated", False), "恰好 50 行不得标截断")
        self.assertEqual(len(by_id["t1-chart"]["series"]), 12)
        self.assertFalse(by_id["t1-chart"].get("truncated", False), "恰好 12 根不得标截断")
        payload_text = a2ui_payload_text(events)
        self.assertIn("row-49", payload_text, "恰好 50 行需完整下发")
        self.assertIn("s11", payload_text, "恰好 12 根需完整下发")
        self.assertEqual(len((data_blocks["t0-keys"]).get("rows") or []), 50)
        self.assertEqual(len((data_blocks["t1-chart"]).get("series") or []), 12)
        diagnostics = done.get("diagnostics") or []
        self.assertFalse(
            any("已截断" in item for item in diagnostics),
            "恰好 50 行/12 根不应出现截断诊断：%r" % diagnostics,
        )

    async def test_chat_log_diagnostics_redaction_and_visibility_guard_unchanged(self):
        chat_logs.record_turn(
            self.admin,
            conversation_id="conv-guard",
            account_id="acc-1",
            role="platform_admin",
            user_message="问",
            answer="答",
            tool_calls=[],
            diagnostics=["组件 t0-keys（Table）超过 50 行（共 63 行），已截断为 50 行", "诊断含 " + SENTINEL_SECRET],
            model="deepseek-flash",
        )
        admin_resp = await self.client.get("/api/chat/logs", params={"conversation_id": "conv-guard"})
        self.assertEqual(admin_resp.status_code, 200, admin_resp.text)
        body = admin_resp.json()
        self.assertTrue(body["redacted"])
        self.assertEqual(len(body["turns"]), 1)
        diagnostics = body["turns"][0]["diagnostics"]
        joined = json.dumps(diagnostics, ensure_ascii=False)
        self.assertTrue(any("已截断" in item for item in diagnostics))
        self.assertNotIn(SENTINEL_SECRET, joined, "日志诊断不得含敏感原值")
        self.assertIn("[已脱敏]", joined, "日志诊断须沿用既有脱敏占位符")

        self.ctx = {**self.ctx, "account_id": "acc-2"}
        self.role = "internal_readonly"
        own = await self.client.get("/api/chat/logs", params={"conversation_id": "conv-guard"})
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(own.json()["turns"], [], "普通内部账号不得看到他人对话日志")
        other = await self.client.get("/api/chat/logs", params={"account_id": "acc-1"})
        self.assertEqual(other.status_code, 403, other.text)
        self.role = "machine"
        forbidden = await self.client.get("/api/chat/logs")
        self.assertEqual(forbidden.status_code, 403, forbidden.text)


class A2uiSanitizeDiagnosticsTests(unittest.TestCase):
    def test_sanitize_diagnostics_include_position_counts_and_are_bounded_idempotent(self):
        long_id = "id-" + "X" * 400 + "\x00"
        long_type = "Script" + "Y" * 300 + "\n"
        long_prop = "bad" + "Z" * 400 + "\t"
        raw = [
            {"id": long_id, "component": long_type},
            {
                "id": "t0-keys",
                "component": "Table",
                "title": "虚拟密钥",
                "columns": ["密钥"],
                "rows": [[SENTINEL_CELL + "-" + SENTINEL_SECRET]],
                long_prop: SENTINEL_SECRET,
                "onClick": "x",
            },
            {"component": "Table", "columns": ["x"], "rows": [["v"]]},
            {
                "id": "t0-a",
                "component": "Table",
                "columns": ["x"],
                "rows": [[str(index)] for index in range(63)],
            },
            {
                "id": "t0-b",
                "component": "BarChart",
                "title": "图",
                "series": [{"label": str(index), "value": index} for index in range(13)],
            },
        ]
        kept, diagnostics = chat_a2ui.sanitize_components(raw)
        self.assertEqual([item.get("id") for item in kept], ["t0-keys", "t0-a", "t0-b"])

        for item in diagnostics:
            for control in ("\x00", "\n", "\r", "\t"):
                self.assertNotIn(control, item, "诊断不得含控制字符：%r" % item)
            self.assertLessEqual(len(item), 300, "诊断需对 id/类型/属性名做长度上限：%r" % item)
            self.assertNotIn(SENTINEL_SECRET, item)
            self.assertNotIn(SENTINEL_CELL, item)

        unknown = [item for item in diagnostics if "不在目录里" in item]
        self.assertEqual(len(unknown), 1, diagnostics)
        self.assertIn("Script", unknown[0])
        self.assertIn("id-", unknown[0], "未知组件诊断需带组件 id")
        self.assertNotIn("X" * 100, unknown[0], "过长组件 id 需截断")

        prop_diags = [item for item in diagnostics if "不在目录属性表里" in item]
        self.assertTrue(
            any("t0-keys" in item and "onClick" in item for item in prop_diags),
            "越界属性诊断需带组件 id 与属性名：%r" % prop_diags,
        )
        self.assertTrue(
            any("t0-keys" in item and "bad" in item for item in prop_diags),
            "长属性名诊断需带组件 id 与截断后的属性名：%r" % prop_diags,
        )
        self.assertNotIn("Z" * 100, "\n".join(prop_diags), "过长属性名需截断")
        self.assertTrue(any("缺 id" in item for item in diagnostics), diagnostics)

        table_diag = [item for item in diagnostics if "t0-a" in item and "已截断" in item]
        self.assertEqual(len(table_diag), 1, diagnostics)
        self.assertIn("63", table_diag[0])
        self.assertIn("50", table_diag[0])
        chart_diag = [item for item in diagnostics if "t0-b" in item and "已截断" in item]
        self.assertEqual(len(chart_diag), 1, diagnostics)
        self.assertIn("13", chart_diag[0])
        self.assertIn("12", chart_diag[0])

        table = next(item for item in kept if item.get("id") == "t0-a")
        chart = next(item for item in kept if item.get("id") == "t0-b")
        self.assertEqual(len(table["rows"]), 50)
        self.assertIs(table.get("truncated"), True)
        self.assertEqual(len(chart["series"]), 12)
        self.assertIs(chart.get("truncated"), True)

        again, more = chat_a2ui.sanitize_components(copy.deepcopy(kept))
        self.assertEqual(more, [], "已清洗输入再清洗不应产生诊断")
        self.assertEqual(again, kept)

    def test_catalog_limits_whitelist_and_boundary_guard_unchanged(self):
        self.assertEqual(
            chat_a2ui.COMPONENTS, ("Column", "Text", "Table", "BarChart", "Form", "TextField", "Button")
        )
        self.assertEqual(chat_a2ui.MAX_TABLE_ROWS, 50)
        self.assertEqual(chat_a2ui.MAX_SERIES, 12)
        self.assertEqual(
            chat_a2ui.ALLOWED_PROPS["Table"], frozenset({"title", "columns", "rows", "truncated", "empty"})
        )
        self.assertEqual(
            chat_a2ui.ALLOWED_PROPS["BarChart"], frozenset({"title", "unit", "series", "truncated"})
        )
        kept, diagnostics = chat_a2ui.sanitize_components(
            [
                {
                    "id": "t",
                    "component": "Table",
                    "columns": ["x"],
                    "rows": [[str(index)] for index in range(50)],
                },
                {
                    "id": "b",
                    "component": "BarChart",
                    "series": [{"label": str(index), "value": index} for index in range(12)],
                },
            ]
        )
        self.assertEqual(len(kept[0]["rows"]), 50)
        self.assertFalse(kept[0].get("truncated", False))
        self.assertEqual(len(kept[1]["series"]), 12)
        self.assertFalse(kept[1].get("truncated", False))
        self.assertFalse(any("已截断" in item for item in diagnostics))
        empty, _ = chat_a2ui.sanitize_components(
            [{"id": "e", "component": "Table", "columns": ["x"], "rows": []}]
        )
        self.assertIs(empty[0].get("empty"), True)
