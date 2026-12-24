"""对话每轮日志（M12.8）单测：脱敏、落库、重启后可查与 v2→v3 迁移。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from server.chat import logs as chat_logs
from server.auth.store import AuthStore


class ChatLogsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "admin.db"
        AuthStore(self.db).initialize()

    def tearDown(self):
        self.tmp.cleanup()

    def test_redact_strips_keys_tokens_hashes_and_sensitive_keys(self):
        raw_key = "sk-" + "a" * 24
        agw_key = "agw-tenant-" + "b" * 64
        hash_text = "c" * 64
        value = {
            "tool": "list_keys",
            "args": {"id": "vk-1", "secret": raw_key},
            "result": {
                "text": "用 " + raw_key + " 和 " + agw_key + " 以及 " + hash_text,
                "authorization": "Bearer abcdefghijklmnop",
                "credential_hint": "sk-…mnop",
                "nested": [{"password": "p@ss", "note": "ok"}],
            },
        }
        redacted = chat_logs.redact_value(value)
        blob = str(redacted)
        for secret in (raw_key, agw_key, hash_text, "Bearer abcdefghijklmnop", "p@ss"):
            self.assertNotIn(secret, blob)
        self.assertIn("[已脱敏]", blob)
        # 非敏感展示字段保留
        self.assertEqual(redacted["result"]["credential_hint"], "sk-…mnop")
        self.assertEqual(redacted["args"]["id"], "vk-1")

    def test_record_and_list_survive_new_connection_and_redact(self):
        tool_calls = [
            {
                "name": "list_keys",
                "args": {"org": "org-a"},
                "ok": True,
                "result": {"ok": True, "keys": [{"id": "vk-1", "key_prefix": "vk_ab"}], "token": "secret-token"},
            },
            {"name": "propose_provider_set_secret", "args": {"id": "deepseek"}, "ok": True, "result": {"ok": True}},
        ]
        log_id = chat_logs.record_turn(
            self.db,
            conversation_id="conv_test1",
            account_id="acct-1",
            role="platform_admin",
            user_message="帮我看看 " + "sk-" + "x" * 16 + " 这个密钥",
            answer="已经查到了 " + "agw-tenant-" + "d" * 64,
            tool_calls=tool_calls,
            diagnostics=["上游结束原因：stop", "Bearer supersecrettoken"],
            model="deepseek-flash",
            status="ok",
            now_iso="2026-12-15T12:00:00Z",
        )
        self.assertIsInstance(log_id, int)
        turns = chat_logs.list_turns(self.db, conversation_id="conv_test1")
        self.assertEqual(len(turns), 1)
        turn = turns[0]
        self.assertEqual(turn["ts"], "2026-12-15T12:00:00Z")
        self.assertEqual(turn["account_id"], "acct-1")
        self.assertEqual(turn["role"], "platform_admin")
        self.assertEqual(turn["model"], "deepseek-flash")
        self.assertEqual(turn["status"], "ok")
        self.assertEqual(turn["tool_calls"][0]["name"], "list_keys")
        self.assertEqual(turn["tool_calls"][0]["args"], {"org": "org-a"})
        self.assertEqual(turn["tool_calls"][0]["result"]["keys"][0]["id"], "vk-1")
        self.assertEqual(turn["diagnostics"], ["上游结束原因：stop", "Bearer [已脱敏]"])
        blob = str(turns)
        self.assertNotIn("x" * 16, blob)
        self.assertNotIn("d" * 64, blob)
        self.assertNotIn("secret-token", blob)
        self.assertNotIn("supersecrettoken", blob)

    def test_conversation_messages_reconstruct_and_filter_account(self):
        chat_logs.record_turn(
            self.db, conversation_id="conv_a", account_id="acct-1", role="internal_readonly",
            user_message="第一问", answer="第一答", tool_calls=[], diagnostics=[], model="m", status="ok",
        )
        chat_logs.record_turn(
            self.db, conversation_id="conv_a", account_id="acct-1", role="internal_readonly",
            user_message="第二问", answer="", tool_calls=[], diagnostics=["失败"], model="m",
            status="error", error="model_failed: 502",
        )
        messages = chat_logs.conversation_messages(self.db, "conv_a", account_id="acct-1")
        self.assertEqual(messages[0], {"role": "user", "content": "第一问"})
        self.assertEqual(messages[1], {"role": "assistant", "content": "第一答"})
        self.assertEqual(messages[2], {"role": "user", "content": "第二问"})
        self.assertEqual(len(messages), 3)
        self.assertEqual(chat_logs.conversation_messages(self.db, "conv_a", account_id="other"), [])
        self.assertEqual(chat_logs.list_turns(self.db, account_id="other"), [])
        self.assertEqual(chat_logs.list_turns(self.db, conversation_id="conv_missing"), [])

    def test_v2_database_is_migrated_to_v3_with_chat_logs_table(self):
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE chat_turn_logs")
        conn.execute("PRAGMA user_version=2")
        conn.commit()
        conn.close()
        AuthStore(self.db).initialize()
        conn = sqlite3.connect(self.db)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertEqual(version, 15)
        self.assertIn("chat_turn_logs", tables)
        # 表已恢复可用
        self.assertIsNotNone(
            chat_logs.record_turn(
                self.db, conversation_id="conv_m", account_id=None, role=None,
                user_message="m", answer="a", tool_calls=[], diagnostics=[], model="m",
            )
        )

    def test_conversation_restores_from_log_after_memory_cleared(self):
        from server.chat import routes as chat

        chat_logs.record_turn(
            self.db, conversation_id="conv_restore", account_id="acct-1", role="platform_admin",
            user_message="问", answer="答", tool_calls=[], diagnostics=[], model="m",
        )
        original = chat._admin_db
        chat._admin_db = lambda: str(self.db)
        try:
            chat._conversations.clear()
            cid, item, fresh = chat._conversation("conv_restore", "acct-1")
            self.assertEqual(cid, "conv_restore")
            self.assertFalse(fresh)
            self.assertEqual(
                item["messages"],
                [{"role": "user", "content": "问"}, {"role": "assistant", "content": "答"}],
            )
            # 别的账号拿同一个编号恢复不了：按新会话处理，不会读到别人的日志
            chat._conversations.clear()
            cid2, _item2, fresh2 = chat._conversation("conv_restore", "other-account")
            self.assertNotEqual(cid2, "conv_restore")
            self.assertTrue(fresh2)
        finally:
            chat._admin_db = original
            chat._conversations.clear()

    def test_in_memory_conversation_is_bound_to_owner_account(self):
        from server.chat import routes as chat

        chat._conversations.clear()
        try:
            cid, item, fresh = chat._conversation(None, "acct-1")
            self.assertFalse(fresh)
            item["messages"].append({"role": "user", "content": "私密内容"})

            same_cid, same_item, same_fresh = chat._conversation(cid, "acct-1")
            self.assertEqual(same_cid, cid)
            self.assertFalse(same_fresh)
            self.assertIs(same_item, item)

            other_cid, other_item, other_fresh = chat._conversation(cid, "acct-2")
            self.assertNotEqual(other_cid, cid)
            self.assertTrue(other_fresh)
            self.assertEqual(other_item["messages"], [])

            admin_cid, admin_item, admin_fresh = chat._conversation(cid, None)
            self.assertEqual(admin_cid, cid)
            self.assertFalse(admin_fresh)
            self.assertEqual(admin_item["messages"], item["messages"])
        finally:
            chat._conversations.clear()

    def test_conversation_api_binds_memory_owner(self):
        import asyncio
        import json
        from server.chat import routes as chat

        chat._conversations.clear()
        cid, item, _fresh = chat._conversation(None, "acct-1")
        item["messages"].append({"role": "user", "content": "私密内容"})
        originals = (chat._session, chat._role_of, chat._allowed, chat._admin_db)
        try:
            chat._session = lambda _request: {"account_id": "acct-1"}
            chat._role_of = lambda _ctx: "internal_readonly"
            chat._allowed = lambda role, action: action == "chat.use"
            chat._admin_db = lambda: str(self.db)
            own = asyncio.run(chat.chat_conversation(None, cid))
            self.assertEqual(own.status_code, 200)
            self.assertEqual(json.loads(own.body)["messages"][0]["content"], "私密内容")

            chat._session = lambda _request: {"account_id": "acct-2"}
            other = asyncio.run(chat.chat_conversation(None, cid))
            self.assertEqual(other.status_code, 404)
            self.assertEqual(json.loads(other.body)["error"], "conversation_not_found")

            chat._role_of = lambda _ctx: "platform_admin"
            admin = asyncio.run(chat.chat_conversation(None, cid))
            self.assertEqual(admin.status_code, 200)
            self.assertEqual(json.loads(admin.body)["messages"][0]["content"], "私密内容")
        finally:
            chat._session, chat._role_of, chat._allowed, chat._admin_db = originals
            chat._conversations.clear()

    def test_oversized_tool_calls_and_diagnostics_stay_valid_json(self):
        huge_tool_calls = [
            {"name": "usage_events", "args": {}, "ok": True, "result": {"rows": ["x" * 12000]}},
            {"name": "list_keys", "args": {}, "ok": True, "result": {"keys": []}},
        ]
        huge_diagnostics = ["诊断 %d %s" % (i, "y" * 400) for i in range(40)]
        log_id = chat_logs.record_turn(
            self.db, conversation_id="conv_big", account_id="acct-1", role="platform_admin",
            user_message="大结果", answer="答", tool_calls=huge_tool_calls,
            diagnostics=huge_diagnostics, model="m", status="ok",
        )
        self.assertIsInstance(log_id, int)
        conn = sqlite3.connect(self.db)
        raw_tools, raw_diag = conn.execute(
            "SELECT tool_calls_json, diagnostics_json FROM chat_turn_logs WHERE id=?", (log_id,)
        ).fetchone()
        conn.close()
        self.assertLessEqual(len(raw_tools), chat_logs.MAX_FIELD_CHARS)
        self.assertLessEqual(len(raw_diag), chat_logs.MAX_FIELD_CHARS)
        parsed_tools = json.loads(raw_tools)
        self.assertIsInstance(parsed_tools, list)
        self.assertEqual(parsed_tools[0]["name"], "usage_events")
        self.assertTrue(parsed_tools[0]["result"]["truncated"])
        self.assertEqual(parsed_tools[-1]["name"], "__truncated__")
        parsed_diag = json.loads(raw_diag)
        self.assertTrue(any("已截断" in item for item in parsed_diag))

        turns = chat_logs.list_turns(self.db, conversation_id="conv_big")
        self.assertEqual(turns[0]["tool_calls"][0]["name"], "usage_events")
        self.assertTrue(turns[0]["diagnostics"])

    def test_logs_api_scopes_non_admin_to_own_account(self):
        import asyncio
        import json
        from server.chat import routes as chat

        for account_id, message in (("acct-1", "我的提问"), ("acct-2", "别人的提问")):
            chat_logs.record_turn(
                self.db, conversation_id="conv_scope", account_id=account_id, role="internal_readonly",
                user_message=message, answer="答", tool_calls=[], diagnostics=[], model="m",
            )
        originals = (chat._session, chat._role_of, chat._allowed, chat._admin_db)
        chat._session = lambda _request: {"account_id": "acct-1"}
        chat._role_of = lambda _ctx: "internal_readonly"
        chat._allowed = lambda role, action: action == "chat.use"
        chat._admin_db = lambda: str(self.db)
        try:
            own = asyncio.run(chat.chat_log_list(None, conversation_id="conv_scope", limit=50))
            data = json.loads(own.body)
            self.assertEqual(own.status_code, 200)
            self.assertTrue(all(turn["account_id"] == "acct-1" for turn in data["turns"]))
            self.assertEqual(len(data["turns"]), 1)
            other = asyncio.run(chat.chat_log_list(None, account_id="acct-2", limit=50))
            self.assertEqual(other.status_code, 403)
        finally:
            chat._session, chat._role_of, chat._allowed, chat._admin_db = originals

    def test_missing_db_is_safe(self):
        missing = Path(self.tmp.name) / "nope.db"
        self.assertEqual(chat_logs.list_turns(missing, conversation_id="conv_x"), [])
        self.assertIsNone(
            chat_logs.record_turn(
                missing, conversation_id="conv_x", account_id=None, role=None,
                user_message="m", answer="", tool_calls=[], diagnostics=[], model="m",
            )
        )


if __name__ == "__main__":
    unittest.main()
