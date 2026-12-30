"""对话日志查看、筛选与导出视图（#118）验收测试：接口契约、权限可见性、导出与脱敏守卫。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import logs as chat_logs
from server.core.timeutil import normalize_rfc3339_utc


def _ints_in(value: object) -> set[int]:
    found: set[int] = set()
    if isinstance(value, bool):
        return found
    if isinstance(value, int):
        found.add(value)
    elif isinstance(value, dict):
        for item in value.values():
            found |= _ints_in(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found |= _ints_in(item)
    return found


class ChatLogsViewerApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        self.store = AuthStore(self.admin)
        self.store.initialize()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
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
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        self.tmp.cleanup()

    def seed(
        self,
        *,
        conversation_id: str = "conv_a",
        account_id: str = "acc-1",
        role: str = "platform_admin",
        ts: str = "2026-12-15T12:00:00Z",
        user_message: str = "问",
        answer: str = "答",
        tool_calls: list[dict] | None = None,
        diagnostics: list[str] | None = None,
        model: str = "deepseek-flash",
        status: str = "ok",
        error: str | None = None,
    ) -> int:
        log_id = chat_logs.record_turn(
            self.admin,
            conversation_id=conversation_id,
            account_id=account_id,
            role=role,
            user_message=user_message,
            answer=answer,
            tool_calls=tool_calls or [],
            diagnostics=diagnostics or [],
            model=model,
            status=status,
            error=error,
            now_iso=ts,
        )
        self.assertIsInstance(log_id, int)
        return int(log_id)

    def insert_raw_turn(
        self,
        *,
        conversation_id: str,
        account_id: str = "acc-1",
        ts: str = "2026-12-15T12:00:00Z",
        user_message: str = "原始行",
        answer: str = "",
        tool_calls_json: str = "[]",
        diagnostics_json: str = "[]",
        model: str = "deepseek-flash",
        status: str = "ok",
        error: str | None = None,
    ) -> int:
        conn = sqlite3.connect(self.admin)
        try:
            cur = conn.execute(
                "INSERT INTO chat_turn_logs(ts, conversation_id, account_id, role, user_message, answer, "
                "tool_calls_json, diagnostics_json, model, status, error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ts,
                    conversation_id,
                    account_id,
                    "internal_readonly",
                    user_message,
                    answer,
                    tool_calls_json,
                    diagnostics_json,
                    model,
                    status,
                    error,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    async def test_legacy_chat_logs_endpoint_keeps_visibility_and_redaction(self):
        """历史守卫：既有 /api/chat/logs 不传新参数时仍按账号可见、已脱敏。"""
        raw_key = "sk-" + "z" * 24
        self.seed(
            conversation_id="conv_legacy",
            account_id="acc-1",
            user_message="我的密钥 " + raw_key,
            tool_calls=[
                {"name": "list_keys", "args": {"org": "org-a"}, "ok": True,
                 "result": {"key": raw_key}}
            ],
            diagnostics=["Bearer " + "q" * 16],
        )
        self.seed(
            conversation_id="conv_other",
            account_id="acc-2",
            user_message="别人的提问",
            answer="别人的回答",
        )

        admin = await self.client.get("/api/chat/logs", params={"conversation_id": "conv_legacy"})
        self.assertEqual(admin.status_code, 200, admin.text)
        admin_body = admin.json()
        self.assertTrue(admin_body["redacted"])
        self.assertEqual(len(admin_body["turns"]), 1)
        self.assertEqual(admin_body["turns"][0]["conversation_id"], "conv_legacy")
        self.assertNotIn(raw_key, admin.text)
        self.assertNotIn("q" * 16, admin.text)
        self.assertIn("[已脱敏]", admin.text)

        self.role = "internal_readonly"
        own = await self.client.get("/api/chat/logs")
        self.assertEqual(own.status_code, 200, own.text)
        own_body = own.json()
        self.assertTrue(own_body["turns"])
        self.assertTrue(all(turn["account_id"] == "acc-1" for turn in own_body["turns"]))
        self.assertNotIn("别人的回答", own.text)

        other = await self.client.get("/api/chat/logs", params={"account_id": "acc-2"})
        self.assertEqual(other.status_code, 403, other.text)
        other_body = other.json()
        self.assertEqual(other_body["error"], "forbidden")
        self.assertEqual(other_body["action"], "chat.use")
        self.assertNotIn("别人的回答", other.text)

    async def test_turns_endpoint_returns_redacted_fields_pagination_and_order(self):
        """AC-1/AC-2：轮次接口完整字段、脱敏与截断标记、ts,id 升序与分页 total。"""
        raw_key = "sk-" + "z" * 24
        raw_hash = "f" * 64
        raw_bearer = "Bearer " + "q" * 16
        huge_tools = [
            {"name": "usage_events", "args": {}, "ok": True, "result": {"rows": ["x" * 12000]}},
            {"name": "list_keys", "args": {}, "ok": True, "result": {"keys": []}},
        ]
        huge_diagnostics = ["诊断 %d %s" % (i, "y" * 400) for i in range(40)]

        id1 = self.seed(
            conversation_id="conv_a", ts="2026-12-15T12:00:02Z", model="m1", status="ok",
            user_message="帮我看看 " + raw_key,
            answer="令牌 " + raw_hash,
            tool_calls=[
                {
                    "name": "list_keys",
                    "args": {"org": "org-a", "password": "p@ss-secret"},
                    "ok": True,
                    "result": {"token": raw_bearer, "keys": [{"id": "vk-1", "key_prefix": "vk_ab"}]},
                }
            ],
            diagnostics=["上游结束原因：stop", raw_bearer],
        )
        id2 = self.seed(
            conversation_id="conv_a", ts="2026-12-15T12:00:00Z", model="m2", status="error",
            user_message="第二问", answer="", diagnostics=["上游失败"], error="model_failed: 502",
        )
        id3 = self.seed(
            conversation_id="conv_a", ts="2026-12-15T12:00:01Z", model="m1", status="cancelled",
            user_message="第三问", answer="部分", diagnostics=["用户停止"], error="client_disconnected",
        )
        id4 = self.seed(
            conversation_id="conv_a", ts="2026-12-15T12:00:01Z", model="m3", status="ok",
            user_message="超大结果", answer="答", tool_calls=huge_tools, diagnostics=huge_diagnostics,
        )
        id5 = self.seed(
            conversation_id="conv_a", ts="2026-12-15T12:00:03Z", model="m1", status="ok",
            user_message="第五问", answer="答",
        )

        default = await self.client.get("/api/chat/logs", params={"conversation_id": "conv_a"})
        self.assertEqual(default.status_code, 200, default.text)
        data = default.json()
        self.assertTrue(data["redacted"])
        self.assertEqual(data["total"], 5)
        self.assertEqual(len(data["turns"]), 5)
        self.assertEqual([turn["id"] for turn in data["turns"]], [id2, id3, id4, id1, id5])
        required_fields = {
            "id", "ts", "conversation_id", "account_id", "role", "user_message", "answer",
            "tool_calls", "diagnostics", "model", "status", "error",
        }
        for turn in data["turns"]:
            self.assertTrue(required_fields.issubset(turn.keys()), turn.keys())

        by_id = {turn["id"]: turn for turn in data["turns"]}
        self.assertEqual(by_id[id1]["tool_calls"][0]["name"], "list_keys")
        self.assertEqual(by_id[id1]["tool_calls"][0]["args"]["org"], "org-a")
        self.assertEqual(by_id[id1]["tool_calls"][0]["args"]["password"], "[已脱敏]")
        self.assertEqual(by_id[id1]["tool_calls"][0]["result"]["keys"][0]["id"], "vk-1")
        self.assertEqual(by_id[id1]["diagnostics"][0], "上游结束原因：stop")
        self.assertIn("[已脱敏]", by_id[id1]["diagnostics"][1])
        self.assertEqual(by_id[id2]["status"], "error")
        self.assertEqual(by_id[id2]["error"], "model_failed: 502")
        self.assertEqual(by_id[id3]["status"], "cancelled")
        self.assertEqual(by_id[id3]["error"], "client_disconnected")
        huge = by_id[id4]
        self.assertTrue(any(call.get("name") == "__truncated__" for call in huge["tool_calls"]))
        self.assertTrue(huge["tool_calls"][0]["result"].get("truncated"))
        self.assertTrue(any("已截断" in item for item in huge["diagnostics"]))
        self.assertNotIn(raw_key, default.text)
        self.assertNotIn(raw_hash, default.text)
        self.assertNotIn(raw_bearer, default.text)
        self.assertNotIn("p@ss-secret", default.text)
        self.assertIn("[已脱敏]", default.text)

        pages: list[int] = []
        for offset in (0, 2, 4):
            resp = await self.client.get(
                "/api/chat/logs",
                params={"conversation_id": "conv_a", "limit": 2, "offset": offset},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            page = resp.json()
            self.assertEqual(page["total"], 5)
            pages.extend(turn["id"] for turn in page["turns"])
        self.assertEqual(pages, [id2, id3, id4, id1, id5])

        beyond = await self.client.get(
            "/api/chat/logs", params={"conversation_id": "conv_a", "limit": 2, "offset": 10}
        )
        self.assertEqual(beyond.status_code, 200, beyond.text)
        self.assertEqual(beyond.json()["turns"], [])
        self.assertEqual(beyond.json()["total"], 5)

        max_page = await self.client.get(
            "/api/chat/logs", params={"conversation_id": "conv_a", "limit": 200}
        )
        self.assertEqual(max_page.status_code, 200, max_page.text)
        self.assertEqual(max_page.json()["total"], 5)

    async def test_turns_endpoint_filters_and_validation(self):
        """AC-2：按会话/账号/时间范围/状态筛选、时间归一化与非法参数 422。"""
        a1 = self.seed(conversation_id="conv_a", account_id="acc-1", ts="2026-12-15T11:00:00Z", status="ok")
        a2 = self.seed(conversation_id="conv_a", account_id="acc-1", ts="2026-12-15T12:30:00Z", status="error")
        b1 = self.seed(conversation_id="conv_b", account_id="acc-1", ts="2026-12-15T13:30:00Z", status="cancelled")
        c1 = self.seed(conversation_id="conv_c", account_id="acc-2", ts="2026-12-15T12:45:00Z", status="error")

        trimmed = await self.client.get(
            "/api/chat/logs", params={"conversation_id": "  conv_a  "}
        )
        self.assertEqual(trimmed.status_code, 200, trimmed.text)
        self.assertEqual([t["id"] for t in trimmed.json()["turns"]], [a1, a2])
        self.assertEqual(trimmed.json()["total"], 2)

        by_account = await self.client.get("/api/chat/logs", params={"account_id": "acc-2"})
        self.assertEqual(by_account.status_code, 200, by_account.text)
        self.assertEqual([t["id"] for t in by_account.json()["turns"]], [c1])
        self.assertEqual(by_account.json()["total"], 1)

        by_status = await self.client.get("/api/chat/logs", params={"status": "error"})
        self.assertEqual(by_status.status_code, 200, by_status.text)
        self.assertEqual([t["id"] for t in by_status.json()["turns"]], [a2, c1])
        self.assertEqual(by_status.json()["total"], 2)

        by_time = await self.client.get(
            "/api/chat/logs",
            params={"from": "2026-12-15T20:00:00+08:00", "to": "2026-12-15T13:00:00Z"},
        )
        self.assertEqual(by_time.status_code, 200, by_time.text)
        self.assertEqual([t["id"] for t in by_time.json()["turns"]], [a2, c1])
        self.assertEqual(by_time.json()["total"], 2)

        combined = await self.client.get(
            "/api/chat/logs", params={"conversation_id": "conv_a", "status": "error"}
        )
        self.assertEqual(combined.status_code, 200, combined.text)
        self.assertEqual([t["id"] for t in combined.json()["turns"]], [a2])
        self.assertEqual(combined.json()["total"], 1)

        cancelled = await self.client.get("/api/chat/logs", params={"status": "cancelled"})
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual([t["id"] for t in cancelled.json()["turns"]], [b1])

        missing = await self.client.get("/api/chat/logs", params={"account_id": "missing"})
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertEqual(missing.json()["turns"], [])
        self.assertEqual(missing.json()["total"], 0)

        invalid_params = [
            {"status": "unknown"},
            {"from": "2026-12-15T12:00:00"},
            {"to": "not-a-time"},
            {"from": "2026-12-16T00:00:00Z", "to": "2026-12-15T00:00:00Z"},
            {"limit": 201},
            {"offset": -1},
        ]
        for params in invalid_params:
            resp = await self.client.get("/api/chat/logs", params=params)
            self.assertEqual(resp.status_code, 422, (params, resp.text))
            self.assertEqual(resp.json().get("error"), "invalid_parameters", (params, resp.text))

    async def test_conversations_endpoint_summarizes_filters_and_paginates(self):
        """AC-2：会话汇总接口的筛选、字段、排序、分页与账号可见性。"""
        self.seed(conversation_id="conv_a", account_id="acc-1", ts="2026-12-15T10:00:00Z",
                  model="m1", status="ok")
        self.seed(conversation_id="conv_a", account_id="acc-1", ts="2026-12-15T11:00:00Z",
                  model="m2", status="error")
        self.seed(conversation_id="conv_b", account_id="acc-1", ts="2026-12-15T11:00:00Z",
                  model="m1", status="ok")
        self.seed(conversation_id="conv_c", account_id="acc-2", ts="2026-12-15T09:00:00Z",
                  model="m3", status="cancelled")
        self.seed(conversation_id="conv_c", account_id="acc-2", ts="2026-12-15T12:00:00Z",
                  model="m3", status="ok")

        default = await self.client.get("/api/chat/logs/conversations")
        self.assertEqual(default.status_code, 200, default.text)
        body = default.json()
        self.assertEqual(body["total"], 3)
        self.assertEqual(
            [item["conversation_id"] for item in body["conversations"]],
            ["conv_c", "conv_a", "conv_b"],
        )
        required_fields = {
            "conversation_id", "account_id", "turn_count", "first_ts", "last_ts", "models", "statuses",
        }
        for item in body["conversations"]:
            self.assertTrue(required_fields.issubset(item.keys()), item.keys())
        by_conv = {item["conversation_id"]: item for item in body["conversations"]}
        conv_a = by_conv["conv_a"]
        self.assertEqual(conv_a["account_id"], "acc-1")
        self.assertEqual(conv_a["turn_count"], 2)
        self.assertEqual(conv_a["first_ts"], "2026-12-15T10:00:00Z")
        self.assertEqual(conv_a["last_ts"], "2026-12-15T11:00:00Z")
        self.assertEqual(set(conv_a["models"]), {"m1", "m2"})
        self.assertEqual(set(conv_a["statuses"]), {"ok", "error"})
        conv_c = by_conv["conv_c"]
        self.assertEqual(conv_c["account_id"], "acc-2")
        self.assertEqual(conv_c["turn_count"], 2)
        self.assertEqual(set(conv_c["models"]), {"m3"})
        self.assertEqual(set(conv_c["statuses"]), {"cancelled", "ok"})

        only_error = await self.client.get(
            "/api/chat/logs/conversations", params={"status": "error"}
        )
        self.assertEqual(only_error.status_code, 200, only_error.text)
        err_body = only_error.json()
        self.assertEqual(err_body["total"], 1)
        self.assertEqual(len(err_body["conversations"]), 1)
        item = err_body["conversations"][0]
        self.assertEqual(item["conversation_id"], "conv_a")
        self.assertEqual(item["turn_count"], 1)
        self.assertEqual(item["first_ts"], "2026-12-15T11:00:00Z")
        self.assertEqual(item["last_ts"], "2026-12-15T11:00:00Z")
        self.assertEqual(set(item["models"]), {"m2"})
        self.assertEqual(set(item["statuses"]), {"error"})

        by_account = await self.client.get(
            "/api/chat/logs/conversations", params={"account_id": "acc-2"}
        )
        self.assertEqual(by_account.status_code, 200, by_account.text)
        acc_body = by_account.json()
        self.assertEqual(acc_body["total"], 1)
        self.assertEqual(acc_body["conversations"][0]["conversation_id"], "conv_c")
        self.assertEqual(acc_body["conversations"][0]["turn_count"], 2)

        from_filter = await self.client.get(
            "/api/chat/logs/conversations", params={"from": "2026-12-15T11:30:00Z"}
        )
        self.assertEqual(from_filter.status_code, 200, from_filter.text)
        from_body = from_filter.json()
        self.assertEqual(from_body["total"], 1)
        self.assertEqual(from_body["conversations"][0]["conversation_id"], "conv_c")
        self.assertEqual(from_body["conversations"][0]["turn_count"], 1)
        self.assertEqual(set(from_body["conversations"][0]["statuses"]), {"ok"})

        to_filter = await self.client.get(
            "/api/chat/logs/conversations", params={"to": "2026-12-15T10:30:00Z"}
        )
        self.assertEqual(to_filter.status_code, 200, to_filter.text)
        to_body = to_filter.json()
        self.assertEqual(to_body["total"], 2)
        self.assertEqual(
            [item["conversation_id"] for item in to_body["conversations"]],
            ["conv_a", "conv_c"],
        )
        self.assertEqual(to_body["conversations"][0]["turn_count"], 1)
        self.assertEqual(to_body["conversations"][1]["turn_count"], 1)

        by_conv_filter = await self.client.get(
            "/api/chat/logs/conversations", params={"conversation_id": "conv_b"}
        )
        self.assertEqual(by_conv_filter.status_code, 200, by_conv_filter.text)
        self.assertEqual(by_conv_filter.json()["total"], 1)

        for offset, expected in ((0, ["conv_c"]), (1, ["conv_a"]), (2, ["conv_b"]), (3, [])):
            page = await self.client.get(
                "/api/chat/logs/conversations", params={"limit": 1, "offset": offset}
            )
            self.assertEqual(page.status_code, 200, page.text)
            paging = page.json()
            self.assertEqual(paging["total"], 3)
            self.assertEqual([item["conversation_id"] for item in paging["conversations"]], expected)

        for params in ({"limit": 101}, {"offset": -1}, {"status": "bogus"}):
            bad = await self.client.get("/api/chat/logs/conversations", params=params)
            self.assertEqual(bad.status_code, 422, (params, bad.text))
            self.assertEqual(bad.json().get("error"), "invalid_parameters", (params, bad.text))

        self.role = "internal_readonly"
        own = await self.client.get("/api/chat/logs/conversations")
        self.assertEqual(own.status_code, 200, own.text)
        own_body = own.json()
        self.assertEqual(own_body["total"], 2)
        self.assertTrue(all(item["account_id"] == "acc-1" for item in own_body["conversations"]))
        self.assertEqual(
            {item["conversation_id"] for item in own_body["conversations"]},
            {"conv_a", "conv_b"},
        )

        other = await self.client.get(
            "/api/chat/logs/conversations", params={"account_id": "acc-2"}
        )
        self.assertEqual(other.status_code, 403, other.text)
        self.assertEqual(other.json()["error"], "forbidden")
        self.assertEqual(other.json()["action"], "chat.use")

        own_explicit = await self.client.get(
            "/api/chat/logs/conversations", params={"account_id": "acc-1"}
        )
        self.assertEqual(own_explicit.status_code, 200, own_explicit.text)
        self.assertEqual(own_explicit.json()["total"], 2)

    async def test_export_endpoint_matches_filtered_turns_headers_and_redaction(self):
        """AC-2/AC-3：导出附件头、与筛选轮次逐条一致、脱敏/截断/损坏 JSON 回退、按账号可见。"""
        raw_key = "sk-" + "z" * 24
        raw_hash = "e" * 64
        raw_bearer = "Bearer " + "q" * 16
        marker_other = "另一账号日志标记-8b7c"
        huge_tools = [
            {"name": "usage_events", "args": {}, "ok": True, "result": {"rows": ["x" * 12000]}},
            {"name": "list_keys", "args": {}, "ok": True, "result": {"keys": []}},
        ]
        huge_diagnostics = ["诊断 %d %s" % (i, "y" * 400) for i in range(40)]

        t1 = self.seed(
            conversation_id="conv_export", account_id="acc-1", ts="2026-12-15T12:00:00Z",
            model="m1", status="ok", user_message="问题 " + raw_key, answer="回答 " + raw_hash,
            tool_calls=[
                {"name": "list_keys", "args": {"secret": raw_key, "org": "org-a"}, "ok": True,
                 "result": {"text": raw_bearer, "keys": [{"id": "vk-1"}]}}
            ],
            diagnostics=["上游结束原因：stop", raw_bearer],
        )
        t2 = self.seed(
            conversation_id="conv_export", account_id="acc-1", ts="2026-12-15T12:00:01Z",
            model="m2", status="error", user_message="失败问题", answer="", diagnostics=["失败"],
            error="model_failed: 502",
        )
        t3 = self.seed(
            conversation_id="conv_export", account_id="acc-1", ts="2026-12-15T12:00:02Z",
            model="m1", status="cancelled", user_message="取消问题", answer="部分",
            diagnostics=["用户停止"], error="client_disconnected",
        )
        t4 = self.insert_raw_turn(
            conversation_id="conv_export", account_id="acc-1", ts="2026-12-15T12:00:03Z",
            user_message="损坏行", tool_calls_json="{broken", diagnostics_json="[not json",
        )
        t5 = self.seed(
            conversation_id="conv_export", account_id="acc-1", ts="2026-12-15T12:00:04Z",
            model="m3", status="ok", user_message="超大结果", answer="答",
            tool_calls=huge_tools, diagnostics=huge_diagnostics,
        )
        t_other_conv = self.seed(
            conversation_id="conv_other", account_id="acc-1", ts="2026-12-15T11:00:00Z",
            user_message="另一个会话", answer="答",
        )
        t_other_account = self.seed(
            conversation_id="conv_admin", account_id="acc-2", ts="2026-12-15T12:30:00Z",
            user_message="别的账号 " + marker_other, answer="答",
        )

        page = await self.client.get(
            "/api/chat/logs", params={"conversation_id": "conv_export", "limit": 2}
        )
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(len(page.json()["turns"]), 2)
        self.assertEqual(page.json()["total"], 5)

        listed = await self.client.get(
            "/api/chat/logs", params={"conversation_id": "conv_export"}
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        listed_turns = listed.json()["turns"]
        self.assertEqual(len(listed_turns), 5)

        exported = await self.client.get(
            "/api/chat/logs/export", params={"conversation_id": "conv_export"}
        )
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertEqual(
            exported.headers.get("content-type", "").lower(),
            "application/json; charset=utf-8",
        )
        disposition = exported.headers.get("content-disposition", "")
        self.assertRegex(
            disposition, r'^attachment; filename="chat-logs-[A-Za-z0-9:._-]+\.json"$'
        )
        self.assertIn("no-store", exported.headers.get("cache-control", "").lower())

        body = exported.json()
        self.assertEqual(set(body.keys()) >= {"exported_at", "redacted", "count", "turns"}, True)
        self.assertTrue(body["redacted"])
        self.assertIsNotNone(normalize_rfc3339_utc(body["exported_at"]))
        self.assertEqual(body["count"], 5)
        self.assertEqual(len(body["turns"]), 5)
        self.assertEqual(body["turns"], listed_turns)
        self.assertEqual(
            [turn["id"] for turn in body["turns"]], [t1, t2, t3, t4, t5]
        )
        by_id = {turn["id"]: turn for turn in body["turns"]}
        self.assertEqual(by_id[t1]["tool_calls"][0]["args"]["secret"], "[已脱敏]")
        self.assertEqual(by_id[t1]["tool_calls"][0]["result"]["keys"][0]["id"], "vk-1")
        self.assertIn("[已脱敏]", by_id[t1]["diagnostics"][1])
        self.assertEqual(by_id[t2]["status"], "error")
        self.assertEqual(by_id[t2]["error"], "model_failed: 502")
        self.assertEqual(by_id[t3]["status"], "cancelled")
        self.assertEqual(by_id[t4]["tool_calls"], [])
        self.assertEqual(by_id[t4]["diagnostics"], [])
        self.assertTrue(any(call.get("name") == "__truncated__" for call in by_id[t5]["tool_calls"]))
        self.assertTrue(by_id[t5]["tool_calls"][0]["result"].get("truncated"))
        self.assertTrue(any("已截断" in item for item in by_id[t5]["diagnostics"]))
        for secret in (raw_key, raw_hash, raw_bearer, "p@ss-secret"):
            self.assertNotIn(secret, exported.text)
        self.assertIn("[已脱敏]", exported.text)

        error_only = await self.client.get(
            "/api/chat/logs/export",
            params={"conversation_id": "conv_export", "status": "error"},
        )
        self.assertEqual(error_only.status_code, 200, error_only.text)
        error_body = error_only.json()
        self.assertEqual(error_body["count"], 1)
        self.assertEqual([turn["id"] for turn in error_body["turns"]], [t2])
        self.assertEqual(error_body["turns"], [listed_turns[1]])

        cancelled_only = await self.client.get(
            "/api/chat/logs/export",
            params={"conversation_id": "conv_export", "status": "cancelled"},
        )
        self.assertEqual(cancelled_only.status_code, 200, cancelled_only.text)
        self.assertEqual(cancelled_only.json()["count"], 1)
        self.assertEqual([turn["id"] for turn in cancelled_only.json()["turns"]], [t3])

        by_account = await self.client.get(
            "/api/chat/logs/export", params={"account_id": "acc-2"}
        )
        self.assertEqual(by_account.status_code, 200, by_account.text)
        account_body = by_account.json()
        self.assertEqual(account_body["count"], 1)
        self.assertEqual([turn["id"] for turn in account_body["turns"]], [t_other_account])
        self.assertIn(marker_other, by_account.text)

        self.role = "internal_readonly"
        own = await self.client.get("/api/chat/logs/export")
        self.assertEqual(own.status_code, 200, own.text)
        own_body = own.json()
        self.assertEqual(own_body["count"], 6)
        self.assertTrue(all(turn["account_id"] == "acc-1" for turn in own_body["turns"]))
        self.assertEqual(
            {turn["id"] for turn in own_body["turns"]},
            {t1, t2, t3, t4, t5, t_other_conv},
        )
        self.assertNotIn(marker_other, own.text)
        self.assertNotIn("别的账号", own.text)

        own_explicit = await self.client.get(
            "/api/chat/logs/export", params={"account_id": "acc-1"}
        )
        self.assertEqual(own_explicit.status_code, 200, own_explicit.text)
        self.assertEqual(own_explicit.json()["count"], 6)

        other = await self.client.get(
            "/api/chat/logs/export", params={"account_id": "acc-2"}
        )
        self.assertEqual(other.status_code, 403, other.text)
        self.assertEqual(other.json()["error"], "forbidden")
        self.assertEqual(other.json()["action"], "chat.use")
        self.assertNotIn(marker_other, other.text)
        self.assertNotIn("content-disposition", {k.lower() for k in other.headers.keys()})

    async def test_export_rejects_over_limit_without_file(self):
        """AC-2：超过 10000 条导出的筛选返回 422 export_too_large，不生成截断附件。"""
        rows = [
            (
                "2026-12-15T12:00:00Z", "conv_overflow", "acc-1", "internal_readonly",
                "消息", "答", "[]", "[]", "m", "ok", None,
            )
        ] * 10001
        conn = sqlite3.connect(self.admin)
        try:
            conn.executemany(
                "INSERT INTO chat_turn_logs(ts, conversation_id, account_id, role, user_message, answer, "
                "tool_calls_json, diagnostics_json, model, status, error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        resp = await self.client.get(
            "/api/chat/logs/export", params={"conversation_id": "conv_overflow"}
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        body = resp.json()
        self.assertEqual(body.get("error"), "export_too_large")
        self.assertIn("缩小", str(body.get("message") or ""))
        self.assertLess(len(resp.content), 2000)
        self.assertNotIn("content-disposition", {k.lower() for k in resp.headers.keys()})
        self.assertNotIn("turns", body)

    async def test_export_records_audit_event_without_body_and_fails_closed(self):
        """AC-2：导出写审计（操作者/来源 IP/筛选/条数/scope/无正文），审计失败 503 拒绝导出。"""
        marker_user = "审计不记录正文标记-user-7c1d"
        marker_answer = "回答正文标记-answer-4b3f"
        marker_tool = "工具结果正文标记-tool-9a2e"
        self.seed(
            conversation_id="conv_audit", account_id="acc-1", ts="2026-12-15T12:00:00Z",
            user_message=marker_user, answer=marker_answer,
            tool_calls=[{"name": "list_keys", "args": {}, "ok": True, "result": {"text": marker_tool}}],
        )
        self.seed(
            conversation_id="conv_other_audit", account_id="acc-2", ts="2026-12-15T12:01:00Z",
            user_message="别人的正文标记-other-6d2c", answer="答",
        )

        exported = await self.client.get(
            "/api/chat/logs/export",
            params={"conversation_id": "conv_audit", "status": "ok"},
        )
        self.assertEqual(exported.status_code, 200, exported.text)
        events = self.store.list_auth_events(event="chat_logs_exported")
        self.assertEqual(len(events), 1, events)
        event = events[0]
        self.assertEqual(event["event"], "chat_logs_exported")
        self.assertEqual(event["actor_id"], "acc-1")
        self.assertTrue(event.get("source_ip"))
        detail = event.get("detail")
        self.assertIsInstance(detail, dict, detail)
        self.assertEqual(detail.get("scope"), "all")
        flattened = json.dumps(detail, ensure_ascii=False, sort_keys=True)
        self.assertIn("conv_audit", flattened)
        self.assertIn("ok", flattened)
        self.assertIn(1, _ints_in(detail))
        serialized = json.dumps(event, ensure_ascii=False, sort_keys=True)
        for marker in (marker_user, marker_answer, marker_tool, "别人的正文标记-other-6d2c"):
            self.assertNotIn(marker, serialized)

        self.role = "internal_readonly"
        own_export = await self.client.get("/api/chat/logs/export")
        self.assertEqual(own_export.status_code, 200, own_export.text)
        events = self.store.list_auth_events(event="chat_logs_exported")
        self.assertEqual(len(events), 2, events)
        own_event = events[0]
        self.assertEqual(own_event["actor_id"], "acc-1")
        own_detail = own_event.get("detail")
        self.assertIsInstance(own_detail, dict, own_detail)
        self.assertEqual(own_detail.get("scope"), "own")
        self.assertIn(1, _ints_in(own_detail))
        own_serialized = json.dumps(own_event, ensure_ascii=False, sort_keys=True)
        for marker in (marker_user, marker_answer, marker_tool, "别人的正文标记-other-6d2c"):
            self.assertNotIn(marker, own_serialized)

        self.role = "platform_admin"
        with mock.patch.object(
            AuthStore, "record_auth_event", side_effect=sqlite3.OperationalError("audit down")
        ):
            failed = await self.client.get(
                "/api/chat/logs/export", params={"conversation_id": "conv_audit"}
            )
        self.assertEqual(failed.status_code, 503, failed.text)
        self.assertEqual(failed.json().get("error"), "admin_db_unavailable")
        self.assertNotIn("content-disposition", {k.lower() for k in failed.headers.keys()})
        self.assertNotIn(marker_user, failed.text)
        self.assertNotIn("turns", failed.json())

    async def test_viewer_routes_require_chat_use_permission(self):
        """AC-3：三个只读路由登记 chat.use；无权限 403，未登录 401。"""
        routes = (
            "/api/chat/logs",
            "/api/chat/logs/conversations",
            "/api/chat/logs/export",
        )
        for path in routes:
            self.assertEqual(perm.classify_route("GET", path), ("action", "chat.use"), path)

        self.role = "machine"
        for path in routes:
            resp = await self.client.get(path)
            self.assertEqual(resp.status_code, 403, (path, resp.text))
            body = resp.json()
            self.assertEqual(body.get("error"), "forbidden", (path, body))
            self.assertEqual(body.get("action"), "chat.use", (path, body))

        self.role = "platform_admin"
        self.ctx = None
        for path in routes:
            resp = await self.client.get(path)
            self.assertEqual(resp.status_code, 401, (path, resp.text))
            self.assertEqual(resp.json().get("error"), "unauthenticated", (path, resp.text))

    async def test_existing_redaction_truncation_and_schema_guard_unchanged(self):
        """AC-3 历史守卫：库表结构与版本号不变，既有脱敏与截断规则继续生效。"""
        conn = sqlite3.connect(self.admin)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = [row[1] for row in conn.execute("PRAGMA table_info(chat_turn_logs)").fetchall()]
            indexes = [
                row[1]
                for row in conn.execute("PRAGMA index_list(chat_turn_logs)").fetchall()
                if not str(row[1]).startswith("sqlite_autoindex")
            ]
            index_columns = [
                row[2]
                for row in conn.execute("PRAGMA index_info(idx_chat_turn_logs_conversation)").fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(version, 15)
        self.assertEqual(
            columns,
            [
                "id", "ts", "conversation_id", "account_id", "role", "user_message", "answer",
                "tool_calls_json", "diagnostics_json", "model", "status", "error",
            ],
        )
        self.assertEqual(indexes, ["idx_chat_turn_logs_conversation"])
        self.assertEqual(index_columns, ["conversation_id", "id"])
        self.assertEqual(chat_logs.MAX_FIELD_CHARS, 8000)

        raw_key = "sk-" + "k" * 24
        log_id = self.seed(
            conversation_id="conv_guard", ts="2026-12-15T12:00:00Z",
            user_message="密钥 " + raw_key,
            tool_calls=[
                {"name": "usage_events", "args": {}, "ok": True, "result": {"rows": ["x" * 12000]}},
                {"name": "list_keys", "args": {}, "ok": True, "result": {"keys": []}},
            ],
            diagnostics=["诊断 %d %s" % (i, "y" * 400) for i in range(40)],
        )
        turns = chat_logs.list_turns(self.admin, conversation_id="conv_guard")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["id"], log_id)
        self.assertNotIn(raw_key, json.dumps(turns, ensure_ascii=False))
        self.assertIn("[已脱敏]", turns[0]["user_message"])
        self.assertTrue(any(call.get("name") == "__truncated__" for call in turns[0]["tool_calls"]))
        self.assertTrue(any("已截断" in item for item in turns[0]["diagnostics"]))
        json.loads(json.dumps(turns[0]["tool_calls"], ensure_ascii=False))
        json.loads(json.dumps(turns[0]["diagnostics"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
