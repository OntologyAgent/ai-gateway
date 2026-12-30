"""议题 #230 会话裁剪提示与 TTL 过期重置：会话状态、会话接口与对话完成事件测试。

只覆盖已审设计 `docs/design/230-chat-session-continue.md` 的行为：最近 20 条上限、裁剪标记、
有效期判定与过期重置、账号隔离、日志保留；模型调用用本地假实现替换，不联网、不碰真实库。
"""

from __future__ import annotations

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
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes

MAX_HISTORY = 20


def utc_ago(seconds: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    name = ""
    for line in text.splitlines():
        if line.startswith("event: "):
            name = line[len("event: "):].strip()
        elif line.startswith("data: "):
            events.append((name, json.loads(line[len("data: "):])))
            name = ""
    return events


class ChatSessionContinueBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        AuthStore(self.admin).initialize()
        self.ctx = {
            "account_id": "acct-1",
            "login_name": "alice",
            "display_name": "Alice",
            "kind": "internal",
            "session_id": "s1",
        }
        self.role = "internal_readonly"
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
        self.model_requests: list[list[dict]] = []
        self.fake_mode = "ok"
        self.reply_text = "答"

        async def fake_ask(messages, allow_tools=True, role=None):
            self.model_requests.append([dict(item) for item in messages])
            if self.fake_mode == "error":
                yield "error", ("model_failed", "模型返回了 500")
                return
            yield "text", self.reply_text
            yield "done", None

        self.ask_patch = mock.patch.object(chat_routes, "_ask_model", fake_ask)
        self.ask_patch.start()
        chat_routes._conversations.clear()

    async def asyncTearDown(self):
        self.ask_patch.stop()
        await self.client.aclose()
        for patch in reversed(self.patches):
            patch.stop()
        chat_routes._conversations.clear()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        self.tmp.cleanup()

    def seed_turns(
        self,
        conversation_id: str,
        turns: int,
        *,
        account_id: str = "acct-1",
        ts: str | None = None,
        start: int = 1,
    ) -> None:
        for index in range(turns):
            number = start + index
            chat_logs.record_turn(
                self.admin,
                conversation_id=conversation_id,
                account_id=account_id,
                role="internal_readonly",
                user_message=f"问{number}",
                answer=f"答{number}",
                tool_calls=[],
                diagnostics=[],
                model="m",
                status="ok",
                now_iso=ts,
            )

    async def post_chat(self, message: str, conversation_id: str | None = None):
        body = {"message": message}
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        resp = await self.client.post("/api/chat", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        events = parse_sse(resp.text)
        done = [data for name, data in events if name == "done"]
        self.assertTrue(done, events)
        return done[-1], events


class ChatSessionContinueTests(ChatSessionContinueBase):
    # ─── AC-1 裁剪提示 ────────────────────────────────────────────────────

    async def test_ac1_done_truncated_true_when_conversation_exceeds_history_limit(self):
        cid = None
        for index in range(1, 11):
            self.reply_text = f"答{index}"
            done, _ = await self.post_chat(f"问{index}", cid)
            cid = done["conversation_id"]
            self.assertIs(done["reset"], False, f"第 {index} 轮正常续聊不带 reset")
            self.assertIs(done["truncated"], False, f"第 {index} 轮共 {index * 2} 条消息，未超过 20 条不应提示裁剪")

        # 第 11 轮：保存前 22 条消息超过 20 条，回答结束的 done 带真实裁剪标记。
        self.reply_text = "答11"
        done, _ = await self.post_chat("问11", cid)
        self.assertEqual(done["conversation_id"], cid)
        self.assertIs(done["truncated"], True)
        self.assertIs(done["reset"], False)

        # 发给模型的是最近 20 条历史（加上本轮消息），不把更早上下文继续传给模型。
        sent = [item for item in self.model_requests[-1] if item.get("role") in ("user", "assistant")]
        self.assertEqual(len(sent), MAX_HISTORY + 1)
        self.assertEqual(sent[0], {"role": "user", "content": "问1"})
        self.assertEqual(sent[-1], {"role": "user", "content": "问11"})

        # 刷新取回：最近 20 条（丢弃最早的问1/答1）且带裁剪标记。
        got = await self.client.get(f"/api/chat/conversation/{cid}")
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertIn("truncated", body)
        self.assertIs(body["truncated"], True)
        self.assertFalse(body.get("reset"))
        self.assertEqual(len(body["messages"]), MAX_HISTORY)
        self.assertEqual(body["messages"][0], {"role": "user", "content": "问2"})
        self.assertEqual(body["messages"][-1], {"role": "assistant", "content": "答11"})

        # 下一轮仍保持裁剪状态，模型只收到最近 20 条历史（问2 起），更早的“问1”不在请求里。
        self.reply_text = "答12"
        self.model_requests.clear()
        done2, _ = await self.post_chat("问12", cid)
        self.assertEqual(done2["conversation_id"], cid)
        self.assertIs(done2["truncated"], True)
        self.assertIs(done2["reset"], False)
        sent2 = [item for item in self.model_requests[-1] if item.get("role") in ("user", "assistant")]
        self.assertEqual(len(sent2), MAX_HISTORY + 1)
        self.assertEqual(sent2[0], {"role": "user", "content": "问2"})
        self.assertEqual(sent2[-1], {"role": "user", "content": "问12"})
        self.assertNotIn("问1", [item.get("content") for item in sent2])

        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.json()["history_limit"], MAX_HISTORY)

    async def test_ac1_restore_from_log_reports_truncated_before_slicing(self):
        over = "conv_restore_over"
        self.seed_turns(over, 11, ts=utc_ago(5))  # 22 条消息
        exact = "conv_restore_exact"
        self.seed_turns(exact, 10, ts=utc_ago(5))  # 20 条消息
        chat_routes._conversations.clear()

        over_resp = await self.client.get(f"/api/chat/conversation/{over}")
        self.assertEqual(over_resp.status_code, 200, over_resp.text)
        over_body = over_resp.json()
        self.assertTrue(over_body["from_log"])
        self.assertEqual(len(over_body["messages"]), MAX_HISTORY)
        self.assertEqual(over_body["messages"][0], {"role": "user", "content": "问2"})
        self.assertEqual(over_body["messages"][-1], {"role": "assistant", "content": "答11"})
        self.assertIs(over_body["truncated"], True)
        self.assertFalse(over_body.get("reset"))

        exact_resp = await self.client.get(f"/api/chat/conversation/{exact}")
        self.assertEqual(exact_resp.status_code, 200, exact_resp.text)
        exact_body = exact_resp.json()
        self.assertTrue(exact_body["from_log"])
        self.assertEqual(len(exact_body["messages"]), MAX_HISTORY)
        self.assertIs(exact_body["truncated"], False)
        self.assertFalse(exact_body.get("reset"))

    async def test_ac1_error_and_internal_done_exits_carry_real_truncated_state(self):
        # 新会话出错：done 也带 reset=false、truncated=false。
        self.fake_mode = "error"
        fresh_done, fresh_events = await self.post_chat("新会话出错")
        self.assertTrue(any(name == "error" for name, _ in fresh_events))
        self.assertIs(fresh_done["reset"], False)
        self.assertIs(fresh_done["truncated"], False)

        # 已裁剪的会话（从 11 轮日志还原）：模型错误出口保留真实 truncated=true。
        self.fake_mode = "ok"
        cid = "conv_error_truncated"
        self.seed_turns(cid, 11, ts=utc_ago(5))
        chat_routes._conversations.clear()
        self.fake_mode = "error"
        self.reply_text = "不会用到"
        done, events = await self.post_chat("问12", cid)
        self.assertTrue(any(name == "error" for name, _ in events))
        self.assertEqual(done["conversation_id"], cid)
        self.assertIs(done["truncated"], True)
        self.assertIs(done["reset"], False)

        # 内部异常出口同样由会话状态生成 done，不写死 truncated=false。
        with mock.patch.object(chat_routes, "_reply", side_effect=RuntimeError("boom")):
            internal_done, internal_events = await self.post_chat("问13", cid)
        self.assertTrue(any(name == "error" for name, _ in internal_events))
        self.assertEqual(internal_done["conversation_id"], cid)
        self.assertIs(internal_done["truncated"], True)
        self.assertIs(internal_done["reset"], False)

    # ─── AC-2 有效期过期重置 ──────────────────────────────────────────────

    async def test_ac2_get_expired_conversation_returns_reset_without_messages_or_memory_write(self):
        old_cid = "conv_expired_get"
        self.seed_turns(old_cid, 2, ts=utc_ago(120))
        chat_routes._conversations.clear()
        with mock.patch.dict(os.environ, {"CHAT_CONVERSATION_TTL_SECONDS": "60"}):
            resp = await self.client.get(f"/api/chat/conversation/{old_cid}")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["conversation_id"], old_cid)
        self.assertEqual(body["messages"], [])
        self.assertIs(body["reset"], True)
        self.assertIs(body["truncated"], False)
        self.assertNotIn("from_log", body)
        # 读接口保持只读，不因刷新过期编号而创建内存会话。
        self.assertNotIn(old_cid, chat_routes._conversations)

    async def test_ac2_post_with_expired_conversation_id_starts_new_session_and_keeps_old_logs(self):
        old_cid = "conv_expired_post"
        self.seed_turns(old_cid, 2, ts=utc_ago(120))
        chat_routes._conversations.clear()
        with mock.patch.dict(os.environ, {"CHAT_CONVERSATION_TTL_SECONDS": "60"}):
            self.model_requests.clear()
            done, _ = await self.post_chat("新问", old_cid)
            new_cid = done["conversation_id"]
            self.assertNotEqual(new_cid, old_cid)
            self.assertTrue(new_cid.startswith("conv_"))
            self.assertIs(done["reset"], True)
            self.assertIs(done["truncated"], False)
            # 过期旧消息不再发给模型：本次请求只有本轮消息。
            self.assertEqual(self.model_requests[-1], [{"role": "user", "content": "新问"}])

            # 新轮次记在新编号下；旧编号日志不删、不改，仍可追查。
            self.assertEqual(
                [turn["user_message"] for turn in chat_logs.list_turns(self.admin, conversation_id=old_cid)],
                ["问1", "问2"],
            )
            self.assertEqual(
                [turn["user_message"] for turn in chat_logs.list_turns(self.admin, conversation_id=new_cid)],
                ["新问"],
            )
            logs = await self.client.get(f"/api/chat/logs?conversation_id={old_cid}")
            self.assertEqual(logs.status_code, 200, logs.text)
            self.assertEqual(len(logs.json()["turns"]), 2)

            # 新会话后续轮次不再带 reset，沿用新编号。
            self.model_requests.clear()
            done2, _ = await self.post_chat("再问", new_cid)
            self.assertEqual(done2["conversation_id"], new_cid)
            self.assertIs(done2["reset"], False)
            self.assertIs(done2["truncated"], False)
            sent_users = [
                item["content"] for item in self.model_requests[-1] if item.get("role") == "user"
            ]
            self.assertEqual(sent_users, ["新问", "再问"])

            # 刷新旧编号仍按过期重置返回空会话；刷新新编号可还原且不再带重置。
            old_get = await self.client.get(f"/api/chat/conversation/{old_cid}")
            self.assertEqual(old_get.status_code, 200, old_get.text)
            old_body = old_get.json()
            self.assertEqual(old_body["messages"], [])
            self.assertIs(old_body["reset"], True)
            self.assertIs(old_body["truncated"], False)
            new_get = await self.client.get(f"/api/chat/conversation/{new_cid}")
            self.assertEqual(new_get.status_code, 200, new_get.text)
            new_body = new_get.json()
            self.assertEqual(
                new_body["messages"],
                [
                    {"role": "user", "content": "新问"},
                    {"role": "assistant", "content": "答"},
                    {"role": "user", "content": "再问"},
                    {"role": "assistant", "content": "答"},
                ],
            )
            self.assertIs(new_body["truncated"], False)
            self.assertFalse(new_body.get("reset"))

    async def test_ac2_ttl_minimum_and_invalid_log_timestamp_restore_without_reset(self):
        # 小于最小值的配置按 60 秒算：90 秒前的日志已过期。
        with mock.patch.dict(os.environ, {"CHAT_CONVERSATION_TTL_SECONDS": "5"}):
            expired_cid = "conv_ttl_floor"
            self.seed_turns(expired_cid, 1, ts=utc_ago(90))
            chat_routes._conversations.clear()
            expired = await self.client.get(f"/api/chat/conversation/{expired_cid}")
            self.assertEqual(expired.status_code, 200, expired.text)
            self.assertEqual(expired.json()["messages"], [])
            self.assertIs(expired.json()["reset"], True)

        # 有效期内（5 秒前）：从日志还原同一编号，不带 reset。
        recent_cid = "conv_recent_restore"
        self.seed_turns(recent_cid, 1, ts=utc_ago(5))
        chat_routes._conversations.clear()
        with mock.patch.dict(os.environ, {"CHAT_CONVERSATION_TTL_SECONDS": "60"}):
            recent = await self.client.get(f"/api/chat/conversation/{recent_cid}")
        self.assertEqual(recent.status_code, 200, recent.text)
        recent_body = recent.json()
        self.assertTrue(recent_body["from_log"])
        self.assertEqual(len(recent_body["messages"]), 2)
        self.assertIs(recent_body["truncated"], False)
        self.assertFalse(recent_body.get("reset"))

        # 日志时间缺失或不可解析：按未过期还原，不阻塞续聊、不误报重置。
        for cid, bad_ts in (("conv_ts_empty", ""), ("conv_ts_bad", "not-a-timestamp")):
            self.seed_turns(cid, 1, ts=utc_ago(5))
            conn = sqlite3.connect(self.admin)
            conn.execute("UPDATE chat_turn_logs SET ts=? WHERE conversation_id=?", (bad_ts, cid))
            conn.commit()
            conn.close()
            chat_routes._conversations.clear()
            got = await self.client.get(f"/api/chat/conversation/{cid}")
            self.assertEqual(got.status_code, 200, got.text)
            data = got.json()
            self.assertTrue(data.get("from_log"), cid)
            self.assertEqual(len(data["messages"]), 2, cid)
            self.assertFalse(data.get("reset"), cid)

    async def test_ac2_missing_and_other_account_conversation_ids_never_report_reset(self):
        # 不存在的编号按新会话处理，不带 reset。
        self.model_requests.clear()
        missing_done, _ = await self.post_chat("新编号", "conv_does_not_exist")
        self.assertNotEqual(missing_done["conversation_id"], "conv_does_not_exist")
        self.assertIs(missing_done["reset"], False)
        self.assertIs(missing_done["truncated"], False)
        self.assertEqual(self.model_requests[-1], [{"role": "user", "content": "新编号"}])

        # 别人（即使日志已过期）拿旧编号：不算过期重置，看不到旧消息；GET 仍 404。
        old_cid = "conv_owned_by_acct1"
        self.seed_turns(old_cid, 2, account_id="acct-1", ts=utc_ago(120))
        chat_routes._conversations.clear()
        self.ctx = dict(self.ctx, account_id="acct-2")
        with mock.patch.dict(os.environ, {"CHAT_CONVERSATION_TTL_SECONDS": "60"}):
            got = await self.client.get(f"/api/chat/conversation/{old_cid}")
            self.assertEqual(got.status_code, 404)
            self.assertEqual(got.json()["error"], "conversation_not_found")
            self.model_requests.clear()
            done, _ = await self.post_chat("别人的新问", old_cid)
        self.assertNotEqual(done["conversation_id"], old_cid)
        self.assertIs(done["reset"], False)
        self.assertIs(done["truncated"], False)
        self.assertEqual(self.model_requests[-1], [{"role": "user", "content": "别人的新问"}])

    # ─── 既有行为保持（实现前即可通过的守卫用例）────────────────────────────

    async def test_legacy_within_ttl_restore_limit_and_account_isolation_guard(self):
        """有效期内清内存后从日志还原、保留最近 20 条、账号隔离；不依赖新增字段。"""
        cid = "conv_guard_restore"
        self.seed_turns(cid, 11, account_id="acct-1", ts=utc_ago(5))
        chat_routes._conversations.clear()
        restored_cid, item, fresh = chat_routes._conversation(cid, "acct-1")
        self.assertEqual(restored_cid, cid)
        self.assertFalse(fresh)
        self.assertEqual(len(item["messages"]), MAX_HISTORY)
        self.assertEqual(item["messages"][0], {"role": "user", "content": "问2"})
        self.assertEqual(item["messages"][-1], {"role": "assistant", "content": "答11"})

        chat_routes._conversations.clear()
        other_cid, other_item, other_fresh = chat_routes._conversation(cid, "acct-2")
        self.assertNotEqual(other_cid, cid)
        self.assertTrue(other_fresh)
        self.assertEqual(other_item["messages"], [])

        unknown_cid, unknown_item, unknown_fresh = chat_routes._conversation("conv_missing_guard", "acct-1")
        self.assertNotEqual(unknown_cid, "conv_missing_guard")
        self.assertTrue(unknown_fresh)
        self.assertEqual(unknown_item["messages"], [])


if __name__ == "__main__":
    unittest.main()
